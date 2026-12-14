import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import CoordinatorAgent
from multi_agent.dbmanager import DBClient, DBManager
from multi_agent.pipelines import PIPELINES
from multi_agent.server import HubServer

TOKEN = "reflow-token"
COUNTS = {"draft": 0, "gate": 0, "final": 0, "seen": []}


@pytest.fixture
def stack():
    COUNTS.update({"draft": 0, "gate": 0, "final": 0, "seen": []})
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()

    dbm = DBManager(":memory:")
    rt_db = AgentRuntime(srv.url, "db-manager",
                         [{"name": "db", "actions": list(DBManager.ACTIONS)}],
                         token=TOKEN, concurrency=4, poll_wait=1)
    dbm.attach(rt_db)
    rt_db.start()

    rt = AgentRuntime(srv.url, "flow-agent",
                      [{"name": "flow", "actions": ["draft", "gate", "final"]}],
                      token=TOKEN, concurrency=4, poll_wait=1)

    def draft(p, c):
        COUNTS["draft"] += 1
        return {"v": COUNTS["draft"]}

    def gate(p, c):
        COUNTS["gate"] += 1
        COUNTS["seen"].append(p.get("_reflow") or {})
        need = int(p.get("pass_after") or 0)
        ok = COUNTS["draft"] >= need
        return {"verdict": "PASS" if ok else "FAIL",
                "reasons": [] if ok else ["缺少关键证据"]}

    def final(p, c):
        COUNTS["final"] += 1
        return {"ok": True, "reflow": p.get("_reflow")}

    rt.add_handler("flow", "draft", draft)
    rt.add_handler("flow", "gate", gate)
    rt.add_handler("flow", "final", final)
    rt.start()

    db = DBClient(srv.url, token=TOKEN)
    ca = CoordinatorAgent(srv.url, token=TOKEN, db=db)
    rt_co = AgentRuntime(srv.url, "coordinator",
                         [{"name": "coordinator",
                           "actions": ["start", "status", "runs", "resume", "notify"]}],
                         token=TOKEN, concurrency=2, poll_wait=1)
    ca.attach(rt_co)
    rt_co.start()

    yield srv, ca
    rt_co.stop()
    rt.stop()
    rt_db.stop()
    srv.stop()
    dbm.close()


def _spec(pass_after, max_rounds=2):
    return {
        "name": "reflow",
        "concurrency": 1,
        "steps": [
            {"name": "draft", "capability": "flow", "action": "draft", "params": {}},
            {"name": "gate", "capability": "flow", "action": "gate",
             "params": {"pass_after": pass_after},
             "depends_on": ["draft"],
             "reflow": {"to": "draft", "on": ["fail"], "max_rounds": max_rounds}},
            {"name": "final", "capability": "flow", "action": "final",
             "params": {}, "depends_on": ["gate"]},
        ],
    }


def test_reflow_rewinds_and_passes(stack):
    """第一轮 FAIL → 打回 draft 重做 → 第二轮 PASS → final 继续。"""
    _, ca = stack
    PIPELINES["reflow"] = _spec(pass_after=2)
    run = ca.coord.start("reflow", {})
    snap = ca.coord.wait(run["run_id"], timeout=30)

    assert snap["state"] == "succeeded", snap
    assert COUNTS["draft"] == 2, "draft 应被重做一次"
    assert COUNTS["gate"] == 2
    assert COUNTS["final"] == 1
    assert snap["steps"]["gate"]["result"]["verdict"] == "PASS"
    assert snap["steps"]["gate"]["reflow_rounds"] == 1
    # 重做时要把"上一轮为什么不过"带回去
    assert COUNTS["seen"][-1].get("round") == 1
    assert COUNTS["seen"][-1].get("verdict") == "fail"


def test_reflow_exhausted_fails_closed(stack):
    """一直判不过：回流 max_rounds 次后按失败收口，下游不许继续。"""
    _, ca = stack
    PIPELINES["reflow"] = _spec(pass_after=99, max_rounds=2)
    run = ca.coord.start("reflow", {})
    snap = ca.coord.wait(run["run_id"], timeout=30)

    assert COUNTS["draft"] == 3, f"应重做 2 轮，实测 {COUNTS['draft']}"
    assert snap["steps"]["gate"]["reflow_exhausted"] is True
    assert snap["steps"]["gate"]["state"] == "failed"
    assert snap["steps"]["final"]["state"] == "skipped"
    assert snap["state"] == "failed"