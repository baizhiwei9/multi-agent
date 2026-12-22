"""持久化/幂等回执/恢复判定/协调者落盘失败处理。"""
from __future__ import annotations

import copy
import time

import pytest

from multi_agent import protocol
from multi_agent.coordinator import Coordinator
from multi_agent.hub import Hub
from multi_agent.store import IdempotencyConflict, TaskStore


# ---------------- TaskStore：幂等载荷指纹 + mutation_receipts ----------------

def test_idempotency_key_dedupes_same_payload_and_rejects_different_payload():
    store = TaskStore(":memory:")
    try:
        t1, created1 = store.create(capability="r", action="a",
                                    params={"x": 1}, idempotency_key="k1")
        t2, created2 = store.create(capability="r", action="a",
                                    params={"x": 1}, idempotency_key="k1")
        assert created1 is True and created2 is False
        assert t2["id"] == t1["id"]
        with pytest.raises(IdempotencyConflict):
            store.create(capability="r", action="a", params={"x": 2},
                         idempotency_key="k1")
        # 换 action 同样冲突
        with pytest.raises(IdempotencyConflict):
            store.create(capability="r", action="b", params={"x": 1},
                         idempotency_key="k1")
        rec = store.receipt("k1")
        assert rec and rec["method"] == "submit"
        assert rec["receipt"]["task_id"] == t1["id"]
        assert rec["payload_hash"]
    finally:
        store.close()


def test_hub_submit_maps_idempotency_conflict_to_protocol_error():
    hub = Hub(db_path=":memory:")
    try:
        t1 = hub.submit(capability="r", action="a", params={"x": 1},
                        idempotency_key="k1")
        t2 = hub.submit(capability="r", action="a", params={"x": 1},
                        idempotency_key="k1")
        assert t2["id"] == t1["id"]
        with pytest.raises(protocol.ProtocolError, match="幂等键"):
            hub.submit(capability="r", action="a", params={"x": 2},
                       idempotency_key="k1")
    finally:
        hub.store.close()


def test_complete_records_applied_and_late_result_receipts():
    hub = Hub(db_path=":memory:")
    try:
        t = hub.store.create(capability="r", action="a", params={})[0]
        hub.store.update(t["id"], state="assigned", agent_id="a1", attempts=1)
        hub.complete(t["id"], "a1", True, result={"v": 1})
        receipts = hub.store.receipts(method="result")
        assert len(receipts) == 1
        assert receipts[0]["status"] == "applied"
        assert receipts[0]["receipt"]["applied"] is True
        assert receipts[0]["receipt"]["state"] == "succeeded"

        # 迟到的重复结果：不能覆盖终态，但要留回执
        hub.complete(t["id"], "a1", False, error={"code": "handler_error",
                                                  "message": "late"})
        snap = hub.store.get(t["id"])
        assert snap["state"] == "succeeded"
        rows = hub.store.receipts(method="result")
        assert any(r["status"] == "ignored_terminal" for r in rows)
        assert any(r["receipt"].get("applied") is False for r in rows)
    finally:
        hub.store.close()


def test_complete_on_queued_task_is_ignored_not_assigned():
    hub = Hub(db_path=":memory:")
    try:
        t = hub.store.create(capability="r", action="a", params={})[0]
        hub.complete(t["id"], "a1", True, result={"v": 1})
        assert hub.store.get(t["id"])["state"] == "queued"
        rec = hub.store.receipts(method="result")[0]
        assert rec["status"] == "ignored_not_assigned"
    finally:
        hub.store.close()


# ---------------- Hub.recover_report：恢复回执与 disposition ----------------

def _recover_task(hub: Hub, state: str, *, age_s: float = 0.0,
                  assigned_before: bool = False) -> str:
    t, _ = hub.store.create(capability="demo", action="echo", params={},
                            timeout_s=10)
    if assigned_before:
        hub.store.update(t["id"], state="assigned", agent_id="old", attempts=1)
        # 把事件历史补成“派过但被超时回收”的形态，再回到 queued
        hub.store.update(t["id"], state="queued", agent_id=None)
    else:
        hub.store.update(t["id"], state=state,
                         agent_id="old" if state == "assigned" else None,
                         attempts=1 if state == "assigned" else 0)
    if age_s:
        with hub.store._lock:
            hub.store._conn.execute(
                "UPDATE tasks SET updated=? WHERE id=?",
                (time.time() - age_s, t["id"]))
            hub.store._conn.commit()
    return t["id"]


def test_recover_report_marks_dispositions_without_overdispatch():
    hub = Hub(db_path=":memory:")
    try:
        fresh_queued = _recover_task(hub, "queued")
        stale_assigned = _recover_task(hub, "assigned", age_s=60)
        retried_queued = _recover_task(hub, "queued", assigned_before=True)

        report = hub.recover_report(max_dispatch=0)
        assert report["requeued"] == 0
        by_id = {d["task_id"]: d for d in report["dispositions"]}
        assert by_id[fresh_queued]["disposition"] == "definitely_not_run"
        assert by_id[fresh_queued]["reason"] == "max_dispatch_reached"
        assert by_id[retried_queued]["disposition"] == "possibly_executed"
        assert by_id[retried_queued]["requeued"] is False
        # 超过 2×timeout_s 的 assigned：判超时收尾，不重派
        stale = hub.store.get(stale_assigned)
        assert stale["state"] == "timeout"
        assert stale["error"]["code"] == "recover_stale"
        assert by_id[stale_assigned]["disposition"] == "possibly_executed_not_retried"
        assert by_id[stale_assigned]["requeued"] is False

        rec = hub.store.receipt(report["recovery_id"])
        assert rec and rec["method"] == "recover"
        assert rec["status"] == "completed"
        assert rec["receipt"]["requeued"] == 0
        assert len(rec["receipt"]["dispositions"]) == 3
    finally:
        hub.store.close()


def test_recover_report_requeues_fresh_work_and_records_receipt():
    hub = Hub(db_path=":memory:")
    try:
        queued = _recover_task(hub, "queued")
        report = hub.recover_report(max_dispatch=1)
        assert report["requeued"] == 1
        row = next(d for d in report["dispositions"]
                   if d["task_id"] == queued)
        assert row["disposition"] == "definitely_not_run"
        assert row["requeued"] is True
        rec = hub.store.receipt(report["recovery_id"])
        assert rec and rec["receipt"]["recovery_id"] == report["recovery_id"]
        # 没有注册 Agent，重派后应迅速失败而不是一直卡 queued
        deadline = time.time() + 2
        while time.time() < deadline:
            if hub.store.get(queued)["state"] in ("failed", "queued"):
                snap = hub.store.get(queued)
                if snap["state"] == "failed":
                    break
            time.sleep(0.02)
        assert hub.store.get(queued)["state"] == "failed"
    finally:
        hub.store.close()


# ---------------- Coordinator：初始落盘严格失败 / checkpoint 后台补写 ----------------

class FakeDB:
    """最小 DBClient 替身：可开关写失败，记录数据与事件。"""

    def __init__(self):
        self.data = {}
        self.events = []
        self.fail = False

    def write(self, collection, key, value, merge=False):
        if self.fail:
            raise OSError("db down")
        if merge:
            cur = self.data.get((collection, key), {})
            cur.update(copy.deepcopy(value))
            self.data[(collection, key)] = cur
        else:
            self.data[(collection, key)] = copy.deepcopy(value)
        return {"ok": True}

    def append(self, stream, payload):
        if self.fail:
            raise OSError("db down")
        self.events.append(copy.deepcopy(payload))
        return {"ok": True}

    def read(self, collection, key):
        val = self.data.get((collection, key))
        return {"found": val is not None, "value": copy.deepcopy(val)}


SPEC = {"name": "mini", "steps": [
    {"name": "s", "capability": "demo", "action": "echo", "params": {}},
]}


def _coord(db: FakeDB) -> Coordinator:
    c = Coordinator("http://hub.invalid", db=db)
    c._execute = lambda *a, **k: None  # type: ignore[assignment]
    c._wake_flush = lambda: None       # type: ignore[assignment]
    return c


def test_coordinator_start_strict_persist_failure_rolls_back_without_pending():
    db = FakeDB()
    db.fail = True
    coord = _coord(db)
    with pytest.raises(RuntimeError, match="落盘失败"):
        coord.start(SPEC, {}, run_id="r_fail", _ephemeral=True)
    assert "r_fail" not in coord._runs
    assert db.data == {}
    st = coord.persistence_status()
    assert st["ok"] is False
    assert st["pending"] is False
    assert st["unsaved"] == []
    assert st["failures"] == 1


def test_coordinator_checkpoint_failure_is_recorded_and_retried():
    db = FakeDB()
    coord = _coord(db)
    run = coord.start(SPEC, {}, run_id="r1", _ephemeral=True)
    assert db.data[("pipeline_runs", "r1")]["run_id"] == "r1"
    assert coord._snapshot("r1")["persistence"]["ok"] is True

    coord._runs["r1"]["state"] = "succeeded"
    db.fail = True
    assert coord._persist(copy.deepcopy(coord._runs["r1"])) is False
    st = coord.persistence_status()
    assert st["ok"] is False and st["pending"] is True
    assert st["unsaved"] == ["r1"]
    assert coord._runs["r1"]["persistence_error"]
    assert coord.status("r1")["persistence"]["ok"] is False

    db.fail = False
    st = coord.flush_pending()
    assert st["ok"] is True and st["pending"] is False and st["unsaved"] == []
    stored = db.data[("pipeline_runs", "r1")]
    assert stored["state"] == "succeeded"
    assert "persistence_error" not in stored


def test_coordinator_resume_strict_persist_failure_restores_snapshot():
    db = FakeDB()
    coord = _coord(db)
    coord.start(SPEC, {}, run_id="r2", _ephemeral=True)
    coord._runs["r2"]["state"] = "failed"
    db.fail = True
    with pytest.raises(RuntimeError, match="落盘失败"):
        coord.resume("r2")
    run = coord._runs["r2"]
    assert run["state"] == "failed"
    assert int(run.get("resume_count") or 0) == 0
    assert db.data[("pipeline_runs", "r2")]["state"] == "running" or \
        db.data[("pipeline_runs", "r2")].get("resume_count", 0) == 0
    st = coord.persistence_status()
    assert st["pending"] is False
