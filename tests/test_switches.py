"""项目开关：wrap_up / plan_graph。

三件事要核：
1. 归一化：非法值直接抛，bool 是简写；
2. 声明义务：有流水线的项目漏写就被 validate 报问题；
3. 生效：LLM 步骤收到 wrap_up、收尾时不再给工具、run 快照能查到开关。
"""
import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import CoordinatorAgent
from multi_agent.dbmanager import DBClient, DBManager
from multi_agent.integrations import llm
from multi_agent.pipelines import PIPELINES
from multi_agent.projects import REGISTRY, Project, RoleSpec
from multi_agent.projects.base import (PLAN_GRAPH_DEFAULTS, WRAP_UP_DEFAULTS,
                                       normalize_plan_graph, normalize_wrap_up)
from multi_agent.server import HubServer

TOKEN = "switch-token"
SEEN = []


# ---------------------------------------------------------------- 归一化
def test_defaults_are_off():
    assert WRAP_UP_DEFAULTS["enabled"] is False
    assert PLAN_GRAPH_DEFAULTS["enabled"] is False
    assert normalize_wrap_up(None) == WRAP_UP_DEFAULTS
    assert normalize_plan_graph(None) == PLAN_GRAPH_DEFAULTS


def test_bool_shorthand():
    assert normalize_wrap_up(True)["enabled"] is True
    assert normalize_plan_graph(True)["enabled"] is True


def test_by_role_and_bounds():
    out = normalize_wrap_up({"enabled": True, "reserve_rounds": 2,
                            "by_role": {"judge": "给裁决"}})
    assert out["reserve_rounds"] == 2 and out["by_role"]["judge"] == "给裁决"
    for bad in ({"reserve_rounds": 9}, {"unknown": 1}, {"by_role": []}):
        with pytest.raises(ValueError):
            normalize_wrap_up(bad)
    with pytest.raises(ValueError):
        normalize_plan_graph({"max_width": 99})


# ---------------------------------------------------------------- 项目声明
def test_project_inherits_and_overrides():
    class Parent(Project):
        name = "switch-parent"
        pipeline = {"name": "switch_parent", "steps": [
            {"name": "a", "capability": "x", "action": "run"}]}
        roles = (RoleSpec("x", ["run"], "示例"),)
        default_params = {"wrap_up": {"enabled": True}, "plan_graph": {"enabled": False}}

    class Child(Parent):
        name = "switch-child"
        default_params = {**Parent.default_params,
                          "plan_graph": {"enabled": True, "max_depth": 6}}

    assert Parent().wrap_up_config()["enabled"] is True
    assert Child().plan_graph_config() == {"enabled": True, "max_depth": 6, "max_width": 4}
    assert Child().describe()["wrap_up"]["enabled"] is True


def test_validate_requires_explicit_declaration():
    class Missing(Project):
        name = "switch-missing"
        pipeline = {"name": "switch_missing", "steps": [
            {"name": "a", "capability": "x", "action": "run"}]}
        roles = (RoleSpec("x", ["run"], "示例"),)

    problems = Missing().validate()
    assert any("default_params 缺 wrap_up" in p for p in problems), problems
    assert any("default_params 缺 plan_graph" in p for p in problems), problems


def test_all_registered_pipeline_projects_declare_switches():
    """注册表里的项目（有流水线的）都要显式声明——这就是“所有项目都要改”的机器检查。"""
    bad = []
    for project in REGISTRY.all():
        if not (project.pipeline or project.extra_pipelines):
            continue
        for key in ("wrap_up", "plan_graph"):
            if key not in (project.default_params or {}):
                bad.append(f"{project.name} 缺 {key}")
    assert not bad, bad


def test_install_pipelines_carries_switches():
    from multi_agent.projects.base import install_pipelines

    install_pipelines()
    spec = PIPELINES["min_report"]
    # 两个开关默认都是关，但必须随流水线登记（项目显式写的就是 false，不靠默认值隐性生效）
    assert spec["wrap_up"]["enabled"] is False
    assert spec["plan_graph"]["enabled"] is False


# ---------------------------------------------------------------- llm 生效
def test_wrap_up_takes_tools_away(monkeypatch):
    seen = []

    def fake_fn(messages, tools):
        seen.append(([dict(m) for m in messages], list(tools)))
        if tools:
            return {"content": "", "tool_calls": [
                {"id": "c1", "function": {"name": "noop", "arguments": "{}"}}]}
        return {"content": "结论：已收口", "tool_calls": []}

    out = llm._chat_with_tools(
        {"max_tool_rounds": 3, "wrap_up": {"enabled": True, "reserve_rounds": 1,
                                          "instruction": "给结论"}},
        "问题", "系统", [{"type": "function", "function": {"name": "noop"}}],
        {"noop": lambda args: {"ok": True}}, fake_fn, 4000, False)

    assert out["ok"] is True and "结论" in out["text"]
    assert out["wrap_up"] == 2, out
    assert seen[-1][1] == [], "收尾轮不能再给工具"
    assert "给结论" in seen[-1][0][0]["content"], "指令要追加进 system"


def test_wrap_up_off_keeps_old_behavior(monkeypatch):
    calls = []

    def fake_fn(messages, tools):
        calls.append(bool(tools))
        return {"content": "直接结论", "tool_calls": []}

    out = llm._chat_with_tools({"max_tool_rounds": 3}, "q", "s",
                               [{"type": "function", "function": {"name": "noop"}}],
                               {}, fake_fn, 4000, False)
    assert out["wrap_up"] == 0 and calls == [True]


# ---------------------------------------------------------------- 编排生效
@pytest.fixture
def stack():
    SEEN.clear()
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    dbm = DBManager(":memory:")
    rt_db = AgentRuntime(srv.url, "db-manager",
                         [{"name": "db", "actions": list(DBManager.ACTIONS)}],
                         token=TOKEN, concurrency=2, poll_wait=1)
    dbm.attach(rt_db)
    rt_db.start()

    rt = AgentRuntime(srv.url, "llm-probe",
                      [{"name": "llm", "actions": ["chat"]}],
                      token=TOKEN, concurrency=2, poll_wait=1)

    def _chat(p, c):
        SEEN.append(dict(p))
        return {"ok": True, "text": "ok"}

    rt.add_handler("llm", "chat", _chat)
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


def test_coordinator_injects_wrap_up_and_snapshots_switches(stack):
    _, ca = stack
    PIPELINES["switch_probe"] = {
        "name": "switch_probe",
        "wrap_up": {"enabled": True, "reserve_rounds": 1, "by_role": {"judge": "给裁决"}},
        "plan_graph": {"enabled": False},
        "steps": [{"name": "ask", "capability": "llm", "action": "chat",
                   "role": "judge", "params": {"prompt": "x"}}],
    }
    run = ca.coord.start("switch_probe", {})
    snap = ca.coord.wait(run["run_id"], timeout=20)
    assert snap["state"] == "succeeded", snap
    assert snap["switches"]["wrap_up"]["enabled"] is True
    assert SEEN[0]["wrap_up"] == {"enabled": True, "reserve_rounds": 1,
                                  "instruction": "给裁决"}, SEEN[0].get("wrap_up")