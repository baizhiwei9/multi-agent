"""issue #207 评论 / #210 #211 #212 回归测试：面板任务队列与面板服务加固。"""
from __future__ import annotations

import base64
import json
import stat
import time
import urllib.request
from pathlib import Path

import pytest

from multi_agent.panel.inventory import PanelState
from multi_agent.panel.server import PanelServer
from multi_agent.panel.workspace import WorkspaceState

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
  retry_backoff: 0
"""


class FakeHub:
    url = "http://hub"
    token = ""
    configured = True
    offline = False

    def __init__(self):
        self.alive = True
        self.rows = {}
        self.submits = []
        self.counter = 0
        self.extra_tasks = []

    def agents(self):
        return [{"agent_id": "a1", "alive": True,
                 "roles": [{"name": "r1", "actions": ["argue"]}],
                 "slots": 4, "in_use": 0, "available_slots": 4,
                 "model": "m", "model_kind": "judge"}]

    def submit(self, capability, action, params, agent_id="", labels=None,
               idempotency_key="", timeout_s=0):
        for row in self.rows.values():
            if idempotency_key and row["idem"] == idempotency_key:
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

    def snapshot(self):
        tasks = [r["task"] for r in self.rows.values()] + list(self.extra_tasks)
        return {"configured": True, "online": True, "offline": False,
                "error": "", "agents": self.agents(), "tasks": tasks}


def _state(tmp_path: Path, hub=None, yaml_text: str = BASE,
           state_name: str = "s.json") -> PanelState:
    src = tmp_path / "p.yaml"
    src.write_text(yaml_text, encoding="utf-8")
    return PanelState(str(src), state_path=str(tmp_path / state_name),
                      hub=hub or FakeHub())


def test_snapshot_strips_inline_attachments_and_detail_returns_full(tmp_path):
    st = _state(tmp_path)
    raw = base64.b64encode(b"hello-image").decode()
    res = st.enqueue_ui_task({
        "windows": {"img": {"type": "image", "base64": raw}},
        "next": "go",
    })
    assert res["ok"] is True
    tid = res["task"]["id"]
    snap_task = next(t for t in st.task_queue_snapshot()["tasks"] if t["id"] == tid)
    files = snap_task["params"]["windows"]["img"]["files"]
    assert files[0].get("omitted_attachment") is True
    assert files[0].get("base64") == ""
    assert raw not in json.dumps(snap_task, ensure_ascii=False)
    detail = st.queue_task_detail(tid)
    assert detail["ok"] is True
    detail_files = detail["task"]["params"]["windows"]["img"]["files"]
    assert detail_files[0].get("base64") == raw


def test_ownership_filters_tasks_running_and_task_graph(tmp_path):
    hub = FakeHub()
    hub.extra_tasks = [
        {"id": "other-1", "capability": "other/r", "action": "argue",
         "params": {"_app": "other"}, "state": "running", "created": 1},
        {"id": "mine-1", "capability": "r1", "action": "argue",
         "params": {"_app": "tq"}, "state": "running", "created": 2},
    ]
    st = _state(tmp_path, hub=hub)
    snap = st.snapshot()
    assert snap["hub"]["tasks_running"] == 1
    assert st.task_graph("other-1")["ok"] is False
    assert st.task_graph("mine-1")["ok"] is True


def test_retry_after_confirmed_terminal_rotates_hub_idempotency_key(tmp_path):
    hub = FakeHub()
    st = _state(tmp_path, hub=hub)
    res = st.enqueue_task({"role": "r1", "action": "argue", "params": {}})
    tid = res["task"]["id"]
    st.tick_queue()
    first = st.queue.get(tid)
    assert first["status"] == "running" and first["hub_task_id"] == "h1"
    hub.finish("h1", state="failed", error="boom")
    st.tick_queue()  # reconcile -> failed
    assert st.queue.get(tid)["status"] == "failed"
    retried = st.retry_queue_task(tid)
    assert retried["ok"] is True
    st.tick_queue()
    second = st.queue.get(tid)
    assert second["hub_task_id"] == "h2"
    assert len(hub.submits) == 2
    assert hub.submits[1]["id"] != hub.submits[0]["id"]


def test_nightly_sweep_reconciles_terminal_hub_task_first(tmp_path):
    hub = FakeHub()
    st = _state(tmp_path, hub=hub)
    res = st.enqueue_task({"role": "r1", "action": "argue", "params": {}})
    tid = res["task"]["id"]
    st.tick_queue()
    st.queue.update(tid, started_at=time.time() - 7200)
    hub.finish("h1", state="succeeded", result={"ok": 1})
    out = st.run_queue_sweep()
    assert out["ok"] is True
    task = st.queue.get(tid)
    assert task["status"] == "succeeded"
    assert task["result"] == {"ok": 1}
    assert out["summary"]["stale"] == 0


def test_ui_claim_lease_heartbeat_and_owner_checked_complete(tmp_path):
    hub = FakeHub()
    st = _state(tmp_path, hub=hub)
    res = st.enqueue_ui_task({"windows": {"w": "x"}, "next": "go"})
    tid = res["task"]["id"]
    claimed = st.claim_ui_queue_task(tid, client="tab-a")
    assert claimed["ok"] is True and claimed["task"]["lease_owner"] == "tab-a"
    assert claimed["task"]["lease_expires_at"]
    assert st.heartbeat_ui_queue_task(tid, "tab-b")["ok"] is False
    assert st.heartbeat_ui_queue_task(tid, "tab-a")["ok"] is True
    assert st.complete_ui_queue_task(tid, True, client="tab-b")["ok"] is False
    # 不带 client 不能绕过已设置 lease_owner 的任务。
    assert st.complete_ui_queue_task(tid, True)["ok"] is False
    assert st.queue.get(tid)["status"] == "running"
    assert st.complete_ui_queue_task(tid, True, client="tab-a")["ok"] is True


def test_ui_queue_does_not_starve_normal_dispatch(tmp_path):
    hub = FakeHub()
    st = _state(tmp_path, hub=hub)
    for i in range(1005):
        assert st.queue.enqueue(
            capability="ui", action="fill", kind="ui",
            params={"windows": {"w": "x"}, "next": "go"},
            source="panel-ui")[0]["id"]
    normal = st.enqueue_task({"role": "r1", "action": "argue", "params": {}})
    assert normal["ok"] is True
    st.tick_queue()
    assert st.queue.get(normal["task"]["id"])["status"] == "running"
    assert len(hub.submits) == 1


def test_conditional_updates_reject_state_races(tmp_path):
    st = _state(tmp_path)
    res = st.enqueue_task({"role": "r1", "action": "argue", "params": {}})
    tid = res["task"]["id"]
    claimed = st.queue.claim(tid, owner="worker-1", lease_seconds=10)
    assert claimed["status"] == "running"
    assert st.queue.cancel(tid, expected_status="queued") is None
    assert st.complete_ui_queue_task(tid, True)["code"] == "bad_request"
    assert st.queue.requeue(
        tid, expected_status="running", expected_owner="worker-2") is None
    assert st.queue.finish(
        tid, "succeeded", expected_status="running",
        expected_owner="worker-1")["status"] == "succeeded"


def test_live_only_enqueue_validates_company_prefix_and_model_kind(tmp_path):
    yaml_text = BASE.replace("profile: tq", "profile: tq\nkind: company")
    hub = FakeHub()
    hub.agents = lambda: [{"agent_id": "a1", "alive": True,
                           "roles": [{"name": "tq/live", "actions": ["run"]},
                                     {"name": "other/live", "actions": ["run"]}],
                           "slots": 1, "in_use": 0, "available_slots": 1,
                           "model": "m", "model_kind": "judge"}]
    st = _state(tmp_path, hub=hub, yaml_text=yaml_text)
    bad_prefix = st.enqueue_task({"role": "other/live", "action": "run"})
    assert bad_prefix["ok"] is False and bad_prefix["code"] == "role_missing"
    bad_kind = st.enqueue_task({"role": "tq/live", "action": "run",
                                "model_kind": "think"})
    assert bad_kind["ok"] is False and bad_kind["code"] == "model_kind_mismatch"
    good = st.enqueue_task({"role": "tq/live", "action": "run",
                            "model_kind": "judge"})
    assert good["ok"] is True and good["task"]["agent_id"] == "a1"


def test_default_ui_upload_dir_isolated_per_profile_and_override(tmp_path):
    st1 = _state(tmp_path, state_name="one.json")
    st2 = _state(tmp_path, state_name="two.json")
    assert st1.ui_upload_dir() != st2.ui_upload_dir()
    assert st1.ui_upload_dir().name == "one.panel_uploads"
    assert st2.ui_upload_dir().name == "two.panel_uploads"
    yaml_override = BASE.replace("  nightly: \"\"",
                                 "  nightly: \"\"\n  ui_upload_dir: shared_up")
    st3 = _state(tmp_path, yaml_text=yaml_override, state_name="three.json")
    assert st3.ui_upload_dir() == (tmp_path / "shared_up").resolve()


def test_workspace_install_hook_fires_for_dynamic_company(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: 园区
apps:
  - id: app1
    title: 基础部门
    profile: {src}
""", encoding="utf-8")
    state = WorkspaceState(str(ws))
    seen = []
    state.set_app_installed_hook(lambda st: seen.append(st.profile.name))
    out = state.register_company({
        "id": "newco",
        "roles": [{"name": "worker", "actions": ["go"]}],
        "models": {"fast": {"kind": "judge", "model": "m", "provider": "x"}},
    })
    assert out["ok"] is True
    assert seen == ["newco"]


def test_token_file_empty_is_overwritten_atomically(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    token_path = tmp_path / "p.yaml.panel_token"
    token_path.write_text("", encoding="utf-8")
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"))
    srv.start_background()
    try:
        assert srv.token
        assert token_path.read_text(encoding="utf-8").strip() == srv.token
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        assert not list(tmp_path.glob("*.panel_token.tmp.*"))
    finally:
        srv.stop()


def test_no_token_warns_and_refuses_non_loopback(tmp_path, capsys):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    with pytest.raises(ValueError, match="拒绝在非回环地址"):
        PanelServer(str(src), port=0, host="0.0.0.0",
                    state_path=str(tmp_path / "s.json"), require_token=False)
    srv = PanelServer(str(src), port=0, host="127.0.0.1",
                      state_path=str(tmp_path / "s.json"), require_token=False)
    srv.start_background()
    try:
        err = capsys.readouterr().err
        assert "未启用 token 鉴权" in err and "127.0.0.1" in err
    finally:
        srv.stop()


def test_reload_updates_wait_js_allowed_on_server_and_page(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"),
                      require_token=False)
    srv.start_background()
    try:
        def page():
            with urllib.request.urlopen(srv.url + "/", timeout=5) as r:
                return r.read().decode()
        assert "let WAIT_JS_ALLOWED = false;" in page()
        src.write_text(BASE.replace('nightly: ""',
                                    'nightly: ""\n  allow_wait_js: true'),
                       encoding="utf-8")
        req = urllib.request.Request(
            srv.url + "/api/reload", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode())
        assert body["wait_js_allowed"] is True
        assert "let WAIT_JS_ALLOWED = true;" in page()
    finally:
        srv.stop()


def test_workspace_wait_js_allowed_uses_selected_app(tmp_path):
    """workspace 多 app：页面与 reload 都必须按 ?app=<id> 选中的应用取 wait.js 开关。"""
    pa = tmp_path / "a.yaml"
    pb = tmp_path / "b.yaml"
    pa.write_text(BASE.replace("profile: tq", "profile: a")
                      .replace('nightly: ""', 'nightly: ""\n  allow_wait_js: true'),
                  encoding="utf-8")
    pb.write_text(BASE.replace("profile: tq", "profile: b"),
                  encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: 多应用测试
apps:
  - id: a
    title: 应用 A
    profile: {pa}
  - id: b
    title: 应用 B
    profile: {pb}
""", encoding="utf-8")
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    try:
        def page(app_id):
            with urllib.request.urlopen(
                    srv.url + "/?app=" + app_id, timeout=5) as r:
                return r.read().decode()

        assert "let WAIT_JS_ALLOWED = true;" in page("a")
        assert "let WAIT_JS_ALLOWED = false;" in page("b")
        req = urllib.request.Request(
            srv.url + "/api/reload?app=b", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode())
        assert body["wait_js_allowed"] is False
        req = urllib.request.Request(
            srv.url + "/api/reload?app=a", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode())
        assert body["wait_js_allowed"] is True
    finally:
        srv.stop()
