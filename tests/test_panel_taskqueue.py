"""面板任务库：SQLite 队列状态机、并发在途上限、夜间巡检与 HTTP 接口。"""
from __future__ import annotations

import base64
import json
import time
import urllib.request
from pathlib import Path

import pytest

from multi_agent.panel.inventory import PanelState
from multi_agent.panel.profile import ProfileError, load_profile
from multi_agent.panel.server import PanelServer
from multi_agent.panel.taskqueue import TaskQueue


BASE = """
profile: tq
models: {fast: {kind: judge, model: "m", provider: "x"}}
agents: [{id: a1, model: fast, roles: [r1]}]
roles: [{name: r1, agent: a1, actions: [argue]}]
task_queue:
  backend: sqlite
  path: queue.db
  concurrency: 2
  nightly: ""
"""


class FakeHub:
    url = "http://hub"
    token = ""
    configured = True
    offline = False

    def __init__(self, alive: bool = True):
        self.alive = alive
        self.rows = {}
        self.submits = []
        self.counter = 0

    def agents(self):
        if not self.alive:
            return []
        return [{"agent_id": "a1", "alive": True,
                 "roles": [{"name": "r1", "actions": ["argue"]},
                           {"name": "tq/agent", "actions": ["run"]}],
                 "slots": 4, "in_use": 0, "available_slots": 4,
                 "model": "m", "model_kind": "judge"}]

    def submit(self, capability, action, params, agent_id="", labels=None,
               idempotency_key="", timeout_s=0):
        for row in self.rows.values():
            if row["idem"] == idempotency_key and idempotency_key:
                return row["task"]
        self.counter += 1
        task = {"id": f"h{self.counter}", "capability": capability,
                "action": action, "params": params, "state": "running",
                "result": None, "error": "", "agent_id": agent_id}
        self.rows[task["id"]] = {"task": task, "idem": idempotency_key}
        self.submits.append(task)
        return task

    def task(self, task_id):
        row = self.rows.get(task_id)
        return row["task"] if row else None

    def finish(self, task_id, state="succeeded", result=None, error=""):
        row = self.rows[task_id]["task"]
        row["state"] = state
        row["result"] = result
        row["error"] = error


def _state(tmp_path: Path, hub=None, yaml_text: str = BASE) -> PanelState:
    src = tmp_path / "p.yaml"
    src.write_text(yaml_text, encoding="utf-8")
    return PanelState(str(src), state_path=str(tmp_path / "s.json"),
                      hub=hub or FakeHub())


def test_profile_task_queue_config_and_validation(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    prof = load_profile(str(src))
    cfg = prof.task_queue
    assert "enabled" not in cfg and cfg["backend"] == "sqlite"
    assert cfg["concurrency"] == 2 and cfg["max_attempts"] == 3
    view = prof.as_dict()["task_queue"]
    assert "password" not in view and view["password_set"] is False

    for bad, text in [
        ("backend", "backend: oracle"),
        ("concurrency", "concurrency: 0"),
        ("nightly", 'nightly: "25:00"'),
    ]:
        y = BASE.replace("backend: sqlite", text) if bad == "backend" else (
            BASE.replace("concurrency: 2", text) if bad == "concurrency"
            else BASE.replace('nightly: ""', text))
        src.write_text(y, encoding="utf-8")
        with pytest.raises(ProfileError):
            load_profile(str(src))

    for text in [
        "ui_upload_dir: [uploads]",
        "ui_upload_roots: uploads",
        "ui_upload_roots: [1]",
        'allow_wait_js: "yes"',
    ]:
        src.write_text(BASE.replace('nightly: ""', f'nightly: ""\n  {text}'),
                       encoding="utf-8")
        with pytest.raises(ProfileError):
            load_profile(str(src))

    src.write_text(BASE.replace("backend: sqlite", "backend: mysql"),
                   encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(str(src))


def test_queue_enqueue_idempotent_and_counts(tmp_path):
    st = _state(tmp_path)
    assert st.queue is not None
    first = st.enqueue_task({"role": "r1", "action": "argue",
                             "params": {"prompt": "hello"},
                             "idempotency_key": "k-1"})
    assert first["ok"] is True and first["queued"] is True
    assert first["task"]["status"] == "queued"
    again = st.enqueue_task({"role": "r1", "action": "argue",
                             "params": {"prompt": "hello"},
                             "idempotency_key": "k-1"})
    assert again["ok"] is True and again["idempotent"] is True
    assert again["task"]["id"] == first["task"]["id"]
    snap = st.task_queue_snapshot()
    assert snap["counts"]["queued"] == 1
    assert snap["counts"]["unfinished"] == 1
    assert snap["tasks"][0]["params"]["prompt"] == "hello"


def test_queue_persists_across_restart(tmp_path):
    st = _state(tmp_path)
    res = st.enqueue_task({"role": "r1", "action": "argue",
                           "params": {"prompt": "重启还在"}})
    tid = res["task"]["id"]
    assert st.queue is not None
    st.queue.close()
    st2 = _state(tmp_path)
    task = st2.queue.get(tid)
    assert task is not None
    assert task["params"]["prompt"] == "重启还在"
    assert st2.task_queue_snapshot()["counts"]["queued"] == 1


def test_history_keeps_30_days_and_purges_older_terminal_only(tmp_path):
    st = _state(tmp_path, FakeHub(alive=False))
    q = st.queue
    assert q is not None
    old, _ = q.enqueue(capability="r1", action="argue",
                       params={"prompt": "old"})
    q.claim(old["id"])
    q.finish(old["id"], "succeeded", result={"text": "old result"})
    q.update(old["id"], finished_at=time.time() - 40 * 86400,
             updated_at=time.time() - 40 * 86400)
    recent, _ = q.enqueue(capability="r1", action="argue",
                          params={"prompt": "recent"})
    q.claim(recent["id"])
    q.finish(recent["id"], "succeeded", result={"text": "recent result"})
    q.update(recent["id"], finished_at=time.time() - 10 * 86400,
             updated_at=time.time() - 10 * 86400)
    queued, _ = q.enqueue(capability="r1", action="argue",
                          params={"prompt": "still queued"})
    summary = st.run_queue_sweep()["summary"]
    assert summary["retention_days"] == 30
    assert summary["purged"] == 1
    assert q.get(old["id"]) is None
    assert q.get(recent["id"])["result"]["text"] == "recent result"
    assert q.get(queued["id"])["status"] == "queued"


def test_task_queue_on_by_default_without_config(tmp_path):
    no_queue = BASE.split("task_queue:")[0]
    src = tmp_path / "p.yaml"
    src.write_text(no_queue, encoding="utf-8")
    st = PanelState(str(src), state_path=str(tmp_path / "s.json"),
                    hub=FakeHub())
    assert st.queue is not None
    snap = st.task_queue_snapshot()
    assert snap["enabled"] is True and snap["backend"] == "sqlite"
    assert snap["configured"] is True
    # 没配 path 时默认落在 state 文件旁边，不同 profile 不共库。
    assert str(tmp_path / "s.task_queue.db") == st.queue.sqlite_path


def test_worker_respects_concurrency_and_finishes_tasks(tmp_path):
    hub = FakeHub()
    st = _state(tmp_path, hub)
    ids = []
    for i in range(3):
        res = st.enqueue_task({"role": "r1", "action": "argue",
                               "params": {"prompt": f"p{i}"}})
        ids.append(res["task"]["id"])
    st.tick_queue()
    snap = st.task_queue_snapshot()
    assert snap["counts"]["running"] == 2 and snap["counts"]["queued"] == 1
    assert len(hub.submits) == 2
    # 提交给 Hub 的载荷带 _round / _app，且每条队列任务有稳定幂等键。
    assert all(s["params"]["_round"] and s["params"]["_app"] == "tq"
               for s in hub.submits)
    # 前两条完成后再 tick，第三条被提交；队列清空后全部 succeeded。
    for s in list(hub.submits):
        hub.finish(s["id"], "succeeded", {"text": "ok"})
    st.tick_queue()
    snap = st.task_queue_snapshot()
    assert snap["counts"]["succeeded"] == 2 and snap["counts"]["running"] == 1
    assert len(hub.submits) == 3
    hub.finish(hub.submits[-1]["id"], "succeeded", {"text": "ok"})
    st.tick_queue()
    snap = st.task_queue_snapshot()
    assert snap["counts"]["succeeded"] == 3
    assert snap["counts"]["unfinished"] == 0
    assert all(t["status"] == "succeeded" for t in snap["tasks"])
    _ = ids


def test_queue_waits_when_no_agent_then_dispatches(tmp_path):
    hub = FakeHub(alive=False)
    st = _state(tmp_path, hub)
    st.enqueue_task({"role": "r1", "action": "argue", "params": {"prompt": "x"}})
    st.tick_queue()
    assert st.task_queue_snapshot()["counts"]["queued"] == 1
    assert hub.submits == []
    hub.alive = True
    st.tick_queue()
    assert st.task_queue_snapshot()["counts"]["running"] == 1
    assert len(hub.submits) == 1


def test_nightly_sweep_requeues_stale_and_failed(tmp_path):
    hub = FakeHub(alive=False)
    st = _state(tmp_path, hub)
    q = st.queue
    assert q is not None
    stale, _ = q.enqueue(capability="r1", action="argue", params={"prompt": "stale"})
    claimed = q.claim(stale["id"])
    assert claimed is not None
    q.update(stale["id"], started_at=time.time() - 7200,
             hub_task_id="lost-task")
    failed, _ = q.enqueue(capability="r1", action="argue", params={"prompt": "fail"})
    q.claim(failed["id"])
    q.finish(failed["id"], "failed", error="boom")
    res = st.run_queue_sweep()
    assert res["ok"] is True
    assert res["summary"]["stale"] == 1 and res["summary"]["requeued"] == 2
    counts = st.task_queue_snapshot()["counts"]
    assert counts["queued"] == 2 and counts["running"] == 0
    t = q.get(failed["id"])
    assert t["status"] == "queued" and "夜间巡检重试" in t["error"]


def test_failed_task_after_max_attempts_keeps_failed(tmp_path):
    st = _state(tmp_path)
    q = st.queue
    assert q is not None
    task, _ = q.enqueue(capability="r1", action="argue",
                        params={"prompt": "x"}, max_attempts=1)
    q.claim(task["id"])
    q.finish(task["id"], "failed", error="boom")
    st.run_queue_sweep()
    assert q.get(task["id"])["status"] == "failed"


def test_cancel_and_manual_retry(tmp_path):
    st = _state(tmp_path, FakeHub(alive=False))
    res = st.enqueue_task({"role": "r1", "action": "argue",
                           "params": {"prompt": "x"}})
    tid = res["task"]["id"]
    assert st.cancel_queue_task(tid)["ok"] is True
    assert st.queue.get(tid)["status"] == "canceled"
    assert st.retry_queue_task(tid)["ok"] is True
    t = st.queue.get(tid)
    assert t["status"] == "queued" and t["attempts"] == 0


def test_ui_task_windows_and_next_are_normalized(tmp_path):
    st = _state(tmp_path, FakeHub(alive=False))
    uploads = tmp_path / "s.panel_uploads"
    uploads.mkdir()
    img = uploads / "a.png"
    img.write_bytes(b"img-bytes")
    ok = st.enqueue_ui_task({
        "windows": {
            "quickGoal": "分析今日半导体",
            "quickImages": {"type": "image", "path": str(img)},
            "dRole": {"type": "select", "value": "M1"},
        },
        "next": {"action": "click", "id": "quickAssignBtn"},
    })
    assert ok["ok"] is True and ok["task"]["kind"] == "ui"
    spec = ok["task"]["params"]
    assert spec["windows"]["quickGoal"]["type"] == "text"
    assert spec["windows"]["quickGoal"]["value"] == "分析今日半导体"
    assert spec["windows"]["quickImages"]["type"] == "image"
    assert spec["windows"]["quickImages"]["files"][0]["name"] == "a.png"
    assert base64.b64decode(
        spec["windows"]["quickImages"]["files"][0]["base64"]) == b"img-bytes"
    assert spec["next"] == {"action": "click", "id": "quickAssignBtn"}
    # fields 列表同样按 id 收成 windows；
    assert st.enqueue_ui_task({
        "fields": [{"id": "quickGoal", "type": "text", "value": "x"}],
        "next": "quickAssignBtn",
    })["ok"] is True
    # 没有窗口 id / 非法 next 都拒绝，不产生半截任务。
    assert st.enqueue_ui_task({"windows": {}})["ok"] is False
    bad = st.enqueue_ui_task({"windows": {"quickGoal": "x"},
                              "next": {"action": "click"}})
    assert bad["ok"] is False and bad["code"] == "bad_request"


def test_ui_task_is_claimed_and_completed_by_page(tmp_path):
    hub = FakeHub(alive=False)
    st = _state(tmp_path, hub)
    res = st.enqueue_ui_task({
        "windows": {"quickGoal": "分析今日半导体"},
        "next": {"action": "click", "id": "quickAssignBtn"},
    })
    tid = res["task"]["id"]
    # 后端 worker 不碰 UI 任务，任务留在 queued 等页面认领。
    st.tick_queue()
    assert st.queue.get(tid)["status"] == "queued"
    claimed = st.claim_ui_queue_task(tid, client="/?app=tq")
    assert claimed["ok"] is True
    assert st.queue.get(tid)["status"] == "running"
    assert st.queue.get(tid)["agent_id"] == "/?app=tq"
    done = st.complete_ui_queue_task(
        tid, True, result={"filled": ["quickGoal"]}, client="/?app=tq")
    assert done["ok"] is True
    task = st.queue.get(tid)
    assert task["status"] == "succeeded"
    assert task["result"]["filled"] == ["quickGoal"]
    assert st.complete_ui_queue_task(tid, True)["ok"] is False


def test_ui_task_failure_is_recorded(tmp_path):
    st = _state(tmp_path)
    res = st.enqueue_ui_task({
        "windows": {"quickGoal": "x"},
        "next": {"action": "click", "id": "quickAssignBtn"},
        "max_attempts": 1,
    })
    tid = res["task"]["id"]
    assert st.claim_ui_queue_task(tid)["ok"] is True
    assert st.complete_ui_queue_task(tid, False, error="页面没有这个按钮")["ok"] is True
    task = st.queue.get(tid)
    assert task["status"] == "failed" and "页面没有这个按钮" in task["error"]


def test_http_task_queue_endpoints(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"),
                 require_token=False)
    srv.start_background()
    base = srv.url
    try:
        def get(path):
            with urllib.request.urlopen(base + path, timeout=5) as r:  # noqa: S310
                return json.loads(r.read().decode("utf-8"))

        def post(path, body):
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode(), method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
                return json.loads(r.read().decode("utf-8"))

        panel = get("/api/panel")
        assert panel["task_queue"]["enabled"] is True
        # 任务库启用时 /api/dispatch 默认先入库，不再要求当前有空闲 Agent。
        res = post("/api/dispatch", {"role": "r1", "action": "argue",
                                     "params": {"prompt": "来自页面"}})
        assert res["ok"] is True and res["queued"] is True
        q = get("/api/task-queue")
        assert q["enabled"] is True and q["counts"]["queued"] == 1
        tid = q["tasks"][0]["id"]
        assert post("/api/task-queue/cancel", {"id": tid})["ok"] is True
        assert get("/api/task-queue")["counts"]["canceled"] == 1
        batch = post("/api/task-queue/enqueue", {"tasks": [
            {"role": "r1", "action": "argue", "params": {"prompt": "a"}},
            {"role": "r1", "action": "argue", "params": {"prompt": "b"}},
        ]})
        assert batch["ok"] is True and batch["enqueued"] == 2
        ui = post("/api/task-queue/ui", {
            "windows": {"quickGoal": {"type": "text", "value": "填窗口"}},
            "next": {"action": "click", "id": "quickAssignBtn"},
        })
        assert ui["ok"] is True and ui["task"]["kind"] == "ui"
        ui_id = ui["task"]["id"]
        # 后端不执行 UI 任务；由页面拉取、认领、填完回报。
        queued = get("/api/task-queue?status=queued&kind=ui&limit=20")
        assert any(t["id"] == ui_id for t in queued["tasks"])
        claimed = post("/api/task-queue/ui/claim",
                       {"id": ui_id, "client": "/?app=tq"})
        assert claimed["ok"] is True and claimed["task"]["status"] == "running"
        done = post("/api/task-queue/ui/complete",
                    {"id": ui_id, "ok": True, "client": "/?app=tq",
                     "result": {"filled": ["quickGoal"]}})
        assert done["ok"] is True and done["task"]["status"] == "succeeded"
        got = get("/api/task-queue?status=succeeded&kind=ui&limit=20")
        assert any(t["id"] == ui_id for t in got["tasks"])
    finally:
        srv.stop()


def test_assign_agent_saves_images_and_passes_attachments(tmp_path, monkeypatch):
    st = _state(tmp_path)
    captured = {}

    def fake_orchestrate(goal, planner=None, wait=False, **kwargs):
        plan = planner("", "") if planner else {"text": "{}"}
        captured["plan"] = json.loads(plan["text"])
        return {"ok": True, "run": {"id": "orch-test"}}

    monkeypatch.setattr(st, "orchestrate", fake_orchestrate)
    raw = base64.b64encode(b"PNG-DATA").decode()
    res = st.assign_agent(
        "带图任务", images=[{"name": "chart.png", "type": "image/png",
                             "data_base64": raw}])
    assert res["ok"] is True
    params = captured["plan"]["nodes"][0]["params"]
    assert params["goal"] == "带图任务"
    atts = params["attachments"]
    assert len(atts) == 1 and atts[0]["name"] == "chart.png"
    path = Path(atts[0]["path"])
    assert path.read_bytes() == b"PNG-DATA"
    assert (tmp_path / "s.panel_uploads").resolve() in path.resolve().parents


def test_assign_agent_uses_custom_upload_dir(tmp_path, monkeypatch):
    uploads = tmp_path / "my-uploads"
    uploads.mkdir()
    yaml_text = BASE.replace('nightly: ""',
                             'nightly: ""\n  ui_upload_dir: my-uploads')
    st = _state(tmp_path, yaml_text=yaml_text)
    captured = {}

    def fake_orchestrate(goal, planner=None, wait=False, **kwargs):
        plan = planner("", "") if planner else {"text": "{}"}
        captured["plan"] = json.loads(plan["text"])
        return {"ok": True, "run": {"id": "orch-test"}}

    monkeypatch.setattr(st, "orchestrate", fake_orchestrate)
    raw = base64.b64encode(b"PNG-DATA").decode()
    res = st.assign_agent(
        "带图任务", images=[{"name": "chart.png", "type": "image/png",
                             "data_base64": raw}])
    assert res["ok"] is True
    path = Path(captured["plan"]["nodes"][0]["params"]["attachments"][0]["path"])
    assert uploads.resolve() in path.resolve().parents
    assert path.read_bytes() == b"PNG-DATA"
