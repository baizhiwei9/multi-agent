"""团队派活、模型类型校验、空闲队伍、嵌套任务与 DAG 调用图。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from multi_agent.client import AgentRuntime, HubClient
from multi_agent.observability import usage_context
from multi_agent.panel.inventory import HubProbe, PanelState
from multi_agent.panel.profile import ProfileError, load_profile

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "config" / "profiles"

BASE = """
profile: t
models:
  deep: {kind: think, model: m1}
  fast: {kind: judge, model: m2}
agents:
  - id: a1
    model: deep
    roles: [r1]
roles:
  - {name: r1, agent: a1, actions: [argue]}
"""


class FakeHub:
    configured = True

    def __init__(self, agents=None, tasks=None):
        self.live_agents = list(agents or [])
        self.hub_tasks = list(tasks or [])
        self.calls = []

    def agents(self):
        return self.live_agents

    def submit(self, capability, action, params, agent_id="", labels=None):
        self.calls.append({"capability": capability, "action": action,
                           "params": params, "agent_id": agent_id})
        return {"id": "t1", "state": "queued"}

    def snapshot(self):
        return {"configured": True, "online": True, "offline": False,
                "agents": self.live_agents, "tasks": self.hub_tasks, "error": ""}


def _state(tmp_path: Path, hub, profile: str = BASE) -> PanelState:
    src = tmp_path / "p.yaml"
    src.write_text(profile, encoding="utf-8")
    return PanelState(str(src), state_path=str(tmp_path / "s.json"), hub=hub)


def _live(agent_id="a1", capability="r1", action="argue"):
    return {"agent_id": agent_id, "alive": True,
            "roles": [{"name": capability, "actions": [action]}]}


def test_debate_stock_profile_exposes_real_app_roles_and_team_manager():
    prof = load_profile(str(PROFILES / "debate_stock.yaml"))
    assert prof.agents["desk"].manager == "supervisor"
    assert "supervisor" in prof.agents["desk"].roles
    assert "run" in prof.roles["supervisor"].actions
    assert prof.roles["analyst_macro"].actions == ["brief"]
    assert prof.roles["news"].actions == ["collect", "triage"]
    assert any(t.model_kind == "think" for t in prof.tasks)
    assert any(t.model_kind == "judge" for t in prof.tasks)


def test_supervisor_is_the_team_driver_in_the_debate_project():
    from examples.detective_panel import project

    installed = project.install(instances=1)
    supervisor = next(r for r in installed.role_specs() if r.name == "supervisor")
    assert "run" in supervisor.actions

    class FakeRuntime:
        def __init__(self):
            self.client = None
            self._handlers = {}

        def add_handler(self, capability, action, fn):
            self._handlers[(capability, action)] = fn

    rt = FakeRuntime()
    installed.register(rt)
    assert ("supervisor", "run") in rt._handlers


def test_manager_must_be_one_of_the_agents_roles(tmp_path):
    bad = BASE.replace("  - id: a1", "  - id: a1\n    manager: nope")
    with pytest.raises(ProfileError, match="manager"):
        _state(tmp_path, FakeHub(), bad)


def test_model_kind_mismatch_is_rejected(tmp_path):
    st = _state(tmp_path, FakeHub([_live()]))
    res = st.dispatch("r1", "argue", {}, model_kind="judge")
    assert res["ok"] is False and res["code"] == "model_kind_mismatch"


def test_team_id_not_in_hub_falls_back_to_capability_routing(tmp_path):
    """profile 里团队 id 是 a1，但 Hub 上是 worker-1：不能拿 a1 当硬标签。"""
    hub = FakeHub([_live("worker-1")])
    st = _state(tmp_path, hub)
    res = st.dispatch("r1", "argue", {}, "a1")
    assert res["ok"] is True
    assert hub.calls[0]["agent_id"] == ""
    assert res["task"]["routed_agent"] == ""


def test_matching_live_team_id_is_sent_as_label(tmp_path):
    hub = FakeHub([_live("a1")])
    st = _state(tmp_path, hub)
    res = st.dispatch("r1", "argue", {}, "a1")
    assert res["ok"] is True
    assert hub.calls[0]["agent_id"] == "a1"
    assert res["task"]["routed_agent"] == "a1"


def test_online_hub_without_supporting_agent_rejects_early(tmp_path):
    hub = FakeHub([_live("a1", capability="other", action="x")])
    st = _state(tmp_path, hub)
    res = st.dispatch("r1", "argue", {})
    assert res["ok"] is False and res["code"] == "agent_offline"
    assert hub.calls == []


def test_nested_submit_inherits_parent_round_and_app():
    client = HubClient("http://hub.invalid")
    captured = {}

    def fake_request(method, path, body=None, timeout=None):
        captured["body"] = body
        return {"id": "child", "state": "queued"}

    client._request = fake_request  # type: ignore[assignment]
    with usage_context.scope(task_id="parent", round="round-1", app="t"):
        client.submit("r2", "argue", {"x": 1})
    params = captured["body"]["params"]
    assert params == {"x": 1, "_parent": "parent",
                      "_round": "round-1", "_app": "t"}


def test_agent_runtime_hides_parent_and_exposes_context():
    rt = AgentRuntime("http://127.0.0.1:1", "a1",
                      [{"name": "r1", "actions": ["argue"]}])
    seen = {}

    def handler(params, ctx):
        seen["params"] = dict(params)
        seen["parent"] = ctx.get("parent_task")
        seen["context"] = usage_context.current()
        return {"ok": True}

    rt.add_handler("r1", "argue", handler)
    rt._post_result = lambda *a, **k: None  # type: ignore[assignment]
    rt._handle({"task_id": "child", "capability": "r1", "action": "argue",
                "params": {"x": 1, "_parent": "parent",
                           "_round": "round-1", "_app": "t"}})
    assert seen["params"] == {"x": 1}
    assert seen["parent"] == "parent"
    assert seen["context"]["round"] == "round-1"


def test_task_graph_uses_parent_edges_and_round(tmp_path):
    root = {"id": "t1", "capability": "debate", "action": "run",
            "state": "assigned", "agent_id": "desk", "created": 1.0, "updated": 2.0,
            "params": {"_round": "round-1"}, "labels": {}, "result": None, "error": None}
    child = {"id": "t2", "capability": "analyst_macro", "action": "brief",
             "state": "succeeded", "agent_id": "research-a", "created": 1.2,
             "updated": 1.8, "params": {"_round": "round-1", "_parent": "t1"},
             "labels": {}, "result": {"text": "done"}, "error": None}
    hub = FakeHub(tasks=[child, root])
    st = _state(tmp_path, hub)
    graph = st.task_graph("t1")
    assert graph["ok"] is True
    assert graph["round"] == "round-1"
    assert {n["id"] for n in graph["nodes"]} == {"t1", "t2"}
    assert graph["edges"] == [{"from": "t1", "to": "t2"}]
    assert any(n["root"] for n in graph["nodes"])
    assert st.snapshot()["latest_round_task"] == "t1"


def test_task_graph_returns_local_graph_for_unsubmitted_task(tmp_path):
    st = _state(tmp_path, HubProbe(""))
    res = st.dispatch("r1", "argue", {})
    graph = st.task_graph(res["task"]["id"])
    assert graph["ok"] is True and len(graph["nodes"]) == 1
    assert graph["nodes"][0]["round"] == res["task"]["round"]


def test_idle_team_reports_roles_and_model_kinds(tmp_path):
    hub = FakeHub([_live("a1")])
    st = _state(tmp_path, hub)
    snap = st.snapshot()
    assert snap["idle_agents"][0]["id"] == "a1"
    assert snap["idle_agents"][0]["roles"] == ["r1"]
    assert snap["idle_agents"][0]["model_kinds"] == ["think"]
