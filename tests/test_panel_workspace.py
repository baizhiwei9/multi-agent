"""园区视图 / 公司部门挂载 / 角色活动 / 轮次费用 / 任务上下文归属。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from multi_agent.client import AgentRuntime
from multi_agent.integrations import llm as llm_layer
from multi_agent.observability import usage_context, usage_store
from multi_agent.panel.costs import collect_cost
from multi_agent.panel.inventory import HubProbe, PanelState
from multi_agent.panel.profile import load_profile
from multi_agent.panel.server import PanelServer
from multi_agent.panel.workspace import (load_workspace, render_workspace_snapshot,
                                         render_company_html, WorkspaceState)

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / "config" / "panel_workspace.yaml"

BASE = """
profile: t
models:
  deep: {kind: think, model: m1}
agents:
  - id: a1
    model: deep
    roles: [r1]
roles:
  - {name: r1, agent: a1, actions: [argue]}
"""


def _state(tmp_path: Path) -> PanelState:
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    return PanelState(str(src), state_path=str(tmp_path / "state.json"), hub=HubProbe(""))


def _workspace(tmp_path: Path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: 园区管理台
apps:
  - id: app1
    title: 基础部门
    profile: {src}
""", encoding="utf-8")
    return ws


def _post_json(url: str, payload: dict):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


# ---------------- 派活目标 / 离线状态 ----------------

def test_dispatch_target_is_sent_as_hub_label(tmp_path):
    """Hub 只认 labels，不认顶层 agent_id；指定 Agent 必须进 labels。"""
    st = _state(tmp_path)
    st.hub = HubProbe("http://hub.invalid")
    captured = {}

    def fake_post(path, body):
        captured["path"] = path
        captured["body"] = body
        return {"id": "hub-1", "state": "queued"}

    st.hub._post = fake_post  # type: ignore[assignment]
    res = st.dispatch("r1", "argue", {"x": 1})
    assert res["ok"] is True
    body = captured["body"]
    assert body["labels"]["agent_id"] == "a1"
    assert "agent_id" not in body
    # 内部上下文不污染页面上展示的用户参数
    assert body["params"]["x"] == 1
    assert body["params"]["_round"] == res["task"]["round"]
    assert body["params"]["_app"] == "t"
    assert res["task"]["params"] == {"x": 1}


def test_dispatch_rejects_agent_that_does_not_own_role(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE.replace("    roles: [r1]", "    roles: [r1]\n  - {id: a2, model: deep, roles: [r2]}") +
                   "  - {name: r2, agent: a2, actions: [argue]}\n", encoding="utf-8")
    st = PanelState(str(src), state_path=str(tmp_path / "s.json"), hub=HubProbe(""))
    res = st.dispatch("r1", "argue", {}, "a2")
    assert res["ok"] is False and res["code"] == "not_in_agent"


def test_offline_hub_is_unknown_not_unconfigured():
    snap = HubProbe("http://127.0.0.1:1", offline=True).snapshot()
    assert snap["offline"] is True
    assert snap["online"] is False
    assert "未探" in snap["error"]


def test_snapshot_marks_offline_in_page_data(tmp_path):
    out = tmp_path / "snap.html"
    render = render_workspace_snapshot(str(WORKSPACE), str(out), offline=True)
    assert render["bytes"] > 3000
    text = out.read_text(encoding="utf-8")
    assert "离线导出" in text and "运行态未知" in text


# ---------------- usage 上下文 / 轮次费用 ----------------

def test_usage_context_flows_into_llm_events():
    captured = []
    llm_layer.add_usage_sink(captured.append)
    try:
        with usage_context.scope(task_id="t1", capability="r1", round="round-1",
                                 app="t", agent_id="a1"):
            llm_layer.emit_usage({"model": "m", "caller": "c",
                                  "usage": {"prompt_tokens": 1}})
    finally:
        llm_layer.remove_usage_sink(captured.append)
    ev = captured[-1]
    assert ev["task_id"] == "t1" and ev["capability"] == "r1"
    assert ev["round"] == "round-1" and ev["app"] == "t"


def test_agent_runtime_sets_context_and_hides_internal_params():
    rt = AgentRuntime("http://127.0.0.1:1", "a1",
                      [{"name": "r1", "actions": ["argue"]}])
    seen = {}

    def handler(params, ctx):
        seen["params"] = dict(params)
        seen["context"] = usage_context.current()
        return {"ok": True}

    rt.add_handler("r1", "argue", handler)
    posted = []
    rt._post_result = lambda *a, **k: posted.append(a)  # type: ignore[assignment]
    rt._handle({"task_id": "t1", "capability": "r1", "action": "argue",
                "params": {"x": 1, "_round": "round-x", "_app": "t"}})
    assert seen["params"] == {"x": 1}
    assert seen["context"]["task_id"] == "t1"
    assert seen["context"]["capability"] == "r1"
    assert seen["context"]["round"] == "round-x"
    assert seen["context"]["app"] == "t"
    assert posted


def test_usage_store_persists_and_groups_by_round_and_role(tmp_path, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_USAGE_DISABLE", raising=False)
    now = datetime.now().astimezone()
    model = "deepseek-ai/DeepSeek-V4.1-Flash"
    for _ in range(2):
        usage_store.record({
            "ts": now.isoformat(), "model": model, "capability": "r1",
            "task_id": "t1", "round": "round-1", "app": "t",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
        }, root=tmp_path)
    usage_store.record({
        "ts": now.isoformat(), "model": model, "capability": "r2",
        "task_id": "t2", "round": "round-2", "app": "t",
        "usage": {"prompt_tokens": 500, "completion_tokens": 50},
    }, root=tmp_path)
    cost = collect_cost(app_name="t", roles=["r1", "r2"], task_ids=["t1", "t2"],
                        now=now, root=tmp_path)
    assert cost["events"] == 3 and cost["metered"] == 3
    assert cost["latest_round"]["round"] == "round-2"
    assert len(cost["rounds"]) == 2
    by_role = {r["role"]: r for r in cost["roles"]}
    assert by_role["r1"]["calls"] == 2 and by_role["r1"]["total"] > 0
    assert cost["total"] == pytest.approx(sum(r["total"] for r in cost["roles"]))
    round_one = next(r for r in cost["rounds"] if r["round"] == "round-1")
    assert round_one["by_task"]["t1"]["calls"] == 2
    assert round_one["by_task"]["t1"]["total"] > 0


# ---------------- workspace / 园区页面 ----------------

def test_default_workspace_lists_debate_stock_as_company():
    ws = load_workspace(str(WORKSPACE))
    assert ws.name == "park"
    ids = [a.id for a in ws.apps]
    assert "debate_stock" in ids and len(ids) >= 2
    assert all(a.connector == "hub" for a in ws.apps)


def test_company_snapshot_has_roles_and_cost(tmp_path):
    out = tmp_path / "company.html"
    res = render_workspace_snapshot(str(WORKSPACE), str(out), offline=True)
    assert set(res["apps"]) >= {"debate_stock", "balance_ai", "meeting"}
    text = out.read_text(encoding="utf-8")
    assert "园区管理台" in text
    assert "analyst_macro" in text
    assert "最近一轮费用" in text and "费用" in text


def test_workspace_server_routes_by_app(tmp_path):
    profile = tmp_path / "p.yaml"
    profile.write_text(BASE, encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: demo
apps:
  - id: app1
    title: 部门一
    profile: {profile}
""", encoding="utf-8")
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    try:
        with urllib.request.urlopen(srv.url + "/", timeout=5) as r:  # noqa: S310
            body = r.read().decode("utf-8")
            assert "部门一" in body and "app1" in body
        with urllib.request.urlopen(srv.url + "/?app=app1", timeout=5) as r:  # noqa: S310
            assert "管理面板" in r.read().decode("utf-8")
        with urllib.request.urlopen(srv.url + "/api/panel?app=app1", timeout=5) as r:  # noqa: S310
            data = json.loads(r.read().decode("utf-8"))
            assert data["counts"]["roles"] == 1
        with urllib.request.urlopen(srv.url + "/api/workspace", timeout=5) as r:  # noqa: S310
            data = json.loads(r.read().decode("utf-8"))
            assert data["apps"][0]["id"] == "app1"
    finally:
        srv.stop()


def test_register_company_http_persists_and_lists(tmp_path):
    ws = _workspace(tmp_path)
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    manifest = {
        "id": "research_lab", "title": "研究部门",
        "description": "八角色研究编排",
        "roles": [
            {"name": "research_lab", "actions": ["explore"],
             "description": "实验官"},
            {"name": "research_report", "actions": ["build"],
             "description": "报告官"},
        ],
    }
    try:
        code, data = _post_json(srv.url + "/api/workspace/companies/register", manifest)
        assert code == 200 and data["ok"] is True
        assert data["company"]["id"] == "research_lab"
        with urllib.request.urlopen(srv.url + "/api/workspace", timeout=5) as r:  # noqa: S310
            snap = json.loads(r.read().decode())
        company = next(a for a in snap["apps"] if a["id"] == "research_lab")
        assert company["title"] == "研究部门"
        assert {r["name"] for r in company["roles"]} == {
            "research_lab/research_lab", "research_lab/research_report"}
        # 重名不能静默覆盖
        code, data = _post_json(srv.url + "/api/workspace/companies/register", manifest)
        assert code == 409 and data["code"] == "company_exists"
        with urllib.request.urlopen(srv.url + "/", timeout=5) as r:  # noqa: S310
            page = r.read().decode()
        assert "研究部门" in page and "公共任务入口" in page and "园区公共 Agent 资源" in page
        # 重新加载 WorkspaceState 也能看到（登记落盘在 companies/*.yaml）
        reloaded = WorkspaceState(str(ws))
        assert reloaded.app("research_lab") is not None
    finally:
        srv.stop()


def test_global_entry_uses_strong_planner_then_company_orchestration(tmp_path):
    ws = _workspace(tmp_path)
    st = WorkspaceState(str(ws))
    res = st.register_company({
        "id": "research_lab", "title": "研究部门",
        "roles": [{"name": "research_lab", "actions": ["explore"]}],
    })
    assert res["ok"] is True
    calls = []

    def fake_orchestrate(goal, **kw):
        calls.append((goal, kw))
        return {"ok": True, "mode": "template_less",
                "run": {"id": "run-1", "state": "running"}}

    for app_state in st.apps.values():
        app_state.orchestrate = fake_orchestrate  # type: ignore[assignment]
    prompts = []

    def planner(prompt, system):
        prompts.append((prompt, system))
        return {"ok": True, "text": json.dumps(
            {"company": "research_lab", "reason": "这是研究类目标"})}

    out = st.orchestrate_global("跑一个因子实验", planner=planner, wait=False)
    assert out["ok"] is True
    assert out["company"]["id"] == "research_lab"
    assert out["route"]["source"] == "llm"
    assert out["route"]["degraded"] is False
    assert "research_lab" in prompts[0][0]
    assert calls and calls[0][0] == "跑一个因子实验"
    assert calls[0][1]["wait"] is False
    # 强模型不可用且目标没有公司/部门/角色关键词：明确报路由不可用，不瞎选
    out = st.orchestrate_global(
        "今天天气怎么样",
        planner=lambda p, s: {"ok": False, "degraded": True, "reason": "no token"},
        wait=False)
    assert out["ok"] is False and out["code"] == "route_unavailable"


def test_register_company_replace_overrides_static_and_survives_reload(tmp_path):
    ws = _workspace(tmp_path)
    st = WorkspaceState(str(ws))
    res = st.register_company({
        "id": "app1", "title": "重登记部门", "replace": True,
        "roles": [{"name": "r1", "actions": ["argue"]}],
    })
    assert res["ok"] is True
    assert next(a for a in st.snapshot()["apps"] if a["id"] == "app1")["title"] == "重登记部门"
    reloaded = WorkspaceState(str(ws))
    snap = reloaded.snapshot()
    app = next(a for a in snap["apps"] if a["id"] == "app1")
    assert app["title"] == "重登记部门"
    assert [r["name"] for r in app["roles"]] == ["app1/r1"]


def test_panel_base_path_serves_links_and_work_entry(tmp_path, monkeypatch):
    """挂到 DSH/Caddy 私有入口下时，/akpark 前缀和页面内链接都要自洽。"""
    monkeypatch.setenv("MULTI_AGENT_PANEL_BASE", "/akpark")
    ws = _workspace(tmp_path)
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    try:
        with urllib.request.urlopen(srv.url + "/akpark/", timeout=5) as r:  # noqa: S310
            page = r.read().decode()
        assert 'href="/akpark/?app=app1"' in page
        assert "/akpark/api/workspace" in page
        assert 'id="registration"' in page
        assert "部门登记" in page and "远程 Agent 登记" in page
        assert 'id="deptManifest"' in page and 'id="remoteAgentCmd"' in page
        assert "Agent 名字（唯一 ID）" in page and "资源类型 / 运行时" in page
        with urllib.request.urlopen(srv.url + "/akpark/?app=app1", timeout=5) as r:  # noqa: S310
            app_page = r.read().decode()
        assert "安排工作" in app_page and 'id="quickGoal"' in app_page
        assert 'id="runningBox"' in app_page and "正在执行" in app_page
        assert 'const BASE = "/akpark"' in app_page
        with urllib.request.urlopen(srv.url + "/akpark/api/workspace", timeout=5) as r:  # noqa: S310
            data = json.loads(r.read().decode())
        assert data["ok"] is True and data["apps"][0]["id"] == "app1"
    finally:
        srv.stop()


def test_lease_and_release_agent_resource(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    st = WorkspaceState(str(ws))
    calls = []
    resource = {
        "id": "resource-1", "roles": ["park/resource"], "companies": [],
        "in_use": 0, "alive": True, "available_slots": 1,
    }

    class FakeHub:
        configured = True

        def submit(self, capability, action, params, agent_id="", labels=None,
                   idempotency_key=""):
            calls.append((capability, action, params, agent_id))
            return {"id": "hub-task", "state": "queued"}

    monkeypatch.setattr(st, "_resources", lambda: [resource])
    monkeypatch.setattr(st, "_hub_for_resources", lambda: FakeHub())
    out = st.lease_resource("app1")
    assert out["ok"] is True and out["agent_id"] == "resource-1"
    assert calls[-1] == ("park/resource", "lease", {"company_id": "app1"},
                         "resource-1")
    # 绑定公司角色后，员工还没释放：申请会被拒绝
    resource.update({"companies": ["app1"], "roles": ["park/resource", "app1/r1"]})
    busy = st.lease_resource("app1", "resource-1")
    assert busy["ok"] is False and busy["code"] == "resource_busy"
    # 还有占用时不能回池
    resource["in_use"] = 1
    assert st.release_resource("resource-1")["code"] == "resource_busy"
    resource["in_use"] = 0
    out = st.release_resource("resource-1", "app1")
    assert out["ok"] is True
    assert calls[-1] == ("park/resource", "release", {"company_id": "app1"},
                         "resource-1")


def test_company_profile_does_not_warn_unowned_agents(tmp_path):
    src = tmp_path / "company.yaml"
    src.write_text("""
profile: demo
title: 测试部门
kind: company
models:
  deep: {kind: think, model: m1}
default_model: deep
roles:
  - {name: "demo/r1", actions: [run]}
""", encoding="utf-8")
    prof = load_profile(str(src))
    assert not any("未归属任何 Agent" in w for w in prof.warnings)
    assert not any("profile 里没有 Agent" in w for w in prof.warnings)


def test_company_page_renders_missing_activity_safely():
    html = render_company_html({
        "workspace": {"name": "w", "title": "W"},
        "apps": [{"id": "x", "title": "X", "profile": {}, "counts": {},
                  "hub": {"configured": False}, "roles": [], "cost": {}}],
        "counts": {},
    }, links=False)
    assert "X" in html and "还没有角色" in html


def test_company_links_keep_panel_token():
    html = render_company_html({
        "workspace": {"name": "w", "title": "W"},
        "apps": [{"id": "x", "title": "X", "profile": {}, "counts": {},
                  "hub": {"configured": False}, "roles": [], "cost": {}}],
        "counts": {},
    }, links=True, token="tok123")
    assert "/?app=x&token=tok123" in html
