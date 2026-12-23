"""无模板编排 + 角色自报 + 面板持久化/幂等。"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from multi_agent.panel.inventory import (
    PanelState, _inject_chain_scope_params, _inject_generic_orch_params,
)
from multi_agent.panel.orchestrate import (
    build_catalog,
    dispatchable_catalog,
    merge_results,
    split_goal,
)
from multi_agent.panel.profile import load_profile
from multi_agent.panel.server import PanelServer

BASE = """
profile: t
title: 测试面板
models:
  deep: {kind: think, model: m1}
  fast: {kind: judge, model: m2}
agents:
  - id: a1
    model: deep
    roles: [research, write]
roles:
  - {name: research, agent: a1, actions: [scan, digest],
     want_to_do: [调研行业], can_do: [写摘要]}
  - {name: write, agent: a1, actions: [draft]}
tasks:
  - id: tpl
    title: 直派模板
    capability: write
    action: draft
    agent: a1
    model_kind: think
    params: {mode: fast}
"""


def _live(agent_id="a1", slots=2, in_use=0):
    return {
        "agent_id": agent_id, "alive": True, "model": "m1",
        "model_kind": "think", "models": ["m1", "m2"],
        "slots": slots, "in_use": in_use,
        "available_slots": max(0, slots - in_use),
        "roles": [
            {"name": "research", "actions": ["scan", "digest"],
             "want_to_do": ["调研行业"], "can_do": ["写摘要", "画图"]},
            {"name": "write", "actions": ["draft"]},
            {"name": "live_only", "actions": ["ping"],
             "want_to_do": ["巡检"], "can_do": ["探活"]},
        ],
    }


def test_catalog_aggregates_shared_pool_for_unowned_role(tmp_path):
    """公司/部门角色没有固定 Agent：catalog 必须从园区资源池里汇总席位，而不是显示 0。"""
    src = tmp_path / "company.yaml"
    src.write_text("""
profile: company
title: 测试部门
models:
  deep: {kind: think, model: m1}
default_model: deep
roles:
  - {name: shared, actions: [scan]}
""", encoding="utf-8")
    prof = load_profile(str(src))
    live = [
        _live("shared-1", slots=2, in_use=1),
        _live("shared-2", slots=3, in_use=0),
    ]
    for a in live:
        a["roles"] = [{"name": "shared", "actions": ["scan"]}]
    cat = build_catalog(prof, live)
    entry = next(c for c in cat if c["role"] == "shared" and c["action"] == "scan")
    assert entry["slots"] == 5
    assert entry["in_use"] == 1
    assert entry["available_slots"] == 4
    assert set(entry["live"]["live_agent_ids"]) == {"shared-1", "shared-2"}


def test_company_catalog_does_not_absorb_other_companies_live_roles(tmp_path):
    src = tmp_path / "company.yaml"
    src.write_text("""
profile: company
title: 测试部门
kind: company
models:
  deep: {kind: think, model: m1}
default_model: deep
roles:
  - {name: "company/r1", actions: [scan]}
""", encoding="utf-8")
    prof = load_profile(str(src))
    live = [_live("shared-1", slots=2, in_use=0)]
    live[0]["roles"] = [
        {"name": "company/r1", "actions": ["scan"]},
        {"name": "other/r2", "actions": ["scan"]},
    ]
    cat = build_catalog(prof, live)
    names = {c["role"] for c in cat}
    assert "company/r1" in names
    assert "other/r2" not in names


class RecordingHub:
    configured = True

    def __init__(self, agents=None, online=True, auto_complete=False):
        self.live_agents = list(agents if agents is not None else [_live()])
        self.online = online
        self.auto_complete = auto_complete
        self.tasks = {}
        self.calls = []
        self._seq = 0
        self._lock = threading.Lock()

    def agents(self):
        return list(self.live_agents) if self.online else None

    def submit(self, capability, action, params, agent_id="", labels=None,
               idempotency_key=""):
        with self._lock:
            if idempotency_key:
                existing = next((t for t in self.tasks.values()
                                 if t.get("idempotency_key") == idempotency_key), None)
                if existing:
                    return existing
            self._seq += 1
            tid = f"t{self._seq}"
            task = {
                "id": tid, "capability": capability, "action": action,
                "params": dict(params), "agent_id": agent_id or "a1",
                "labels": dict(labels or {}), "state": "queued",
                "created": time.time(), "updated": time.time(),
                "idempotency_key": idempotency_key,
            }
            if self.auto_complete:
                task["state"] = "succeeded"
                task["result"] = {"summary": f"{capability}/{action} ok"}
            self.tasks[tid] = task
            self.calls.append({"id": tid, "capability": capability,
                               "action": action, "params": dict(params),
                               "agent_id": agent_id,
                               "idempotency_key": idempotency_key})
            return dict(task)

    def task(self, task_id):
        with self._lock:
            t = self.tasks.get(task_id)
            return dict(t) if t else None

    def finish(self, task_id, state="succeeded", result=None, error=None):
        with self._lock:
            t = self.tasks[task_id]
            t["state"] = state
            t["result"] = result
            t["error"] = error
            t["updated"] = time.time()
            return dict(t)

    def snapshot(self):
        return {"configured": True, "online": self.online,
                "offline": not self.online, "error": "",
                "agents": list(self.live_agents) if self.online else [],
                "tasks": [dict(t) for t in self.tasks.values()]}


def _state(tmp_path: Path, hub, profile: str = BASE, **kw) -> PanelState:
    src = tmp_path / "p.yaml"
    src.write_text(profile, encoding="utf-8")
    return PanelState(str(src), state_path=str(tmp_path / "state.json"),
                      hub=hub, **kw)


def _plan(*nodes):
    return {"goal": "g", "nodes": list(nodes)}


def _node(nid, capability, action, blocked_by=None, **kw):
    node = {
        "id": nid, "question": f"完成 {nid}",
        "capability": capability, "action": action,
        "blocked_by": list(blocked_by or []),
    }
    node.update(kw)
    return node


def _wait_until(fn, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = fn()
        if val:
            return val
        time.sleep(0.02)
    raise AssertionError("等待条件超时")


# ---------------- 能力目录 + 角色自报 ----------------

def test_catalog_merges_profile_live_slots_and_live_only(tmp_path):
    hub = RecordingHub()
    st = _state(tmp_path, hub)
    cat = build_catalog(st.profile, hub.agents())
    pairs = {(c["role"], c["action"]): c for c in cat}
    assert ("research", "scan") in pairs and ("research", "digest") in pairs
    r = pairs[("research", "scan")]
    assert r["model"] == "m1" and r["slots"] == 2
    assert r["available_slots"] == 2
    assert "写摘要" in r["can_do"] and "画图" in r["can_do"]
    # Hub-only 角色也进入目录，且可派
    assert ("live_only", "ping") in pairs
    assert pairs[("live_only", "ping")]["profile_defined"] is False
    assert pairs[("live_only", "ping")]["deployable"] is True
    # 自报 can_do 里没有注册成 action 的东西不会变成可派动作
    assert not any(c["action"] == "画图" for c in cat)
    assert len(dispatchable_catalog(cat)) == 4
    snap = st.snapshot()
    assert snap["dispatchable_actions"]
    assert snap["agents"][0]["slots"] == 2
    assert snap["agents"][0]["available_slots"] == 2
    assert snap["agents"][0]["live_models"] == ["m1", "m2"]


def test_direct_dispatch_to_live_only_agent_and_idle_report(tmp_path):
    extra = {
        "agent_id": "b1", "alive": True, "model": "m2", "model_kind": "judge",
        "models": ["m2"], "slots": 1, "in_use": 0, "available_slots": 1,
        "roles": [{"name": "outside", "actions": ["ping"],
                   "want_to_do": ["外部任务"], "can_do": ["探活"]}],
    }
    hub = RecordingHub([_live("a1"), extra])
    st = _state(tmp_path, hub)
    res = st.dispatch("outside", "ping", {"x": 1})
    assert res["ok"] is True and res["task"].get("live_only") is True
    # 不指定 Agent 时把选人交给 Hub，让空闲槽位/负载规则生效
    assert hub.calls[-1]["capability"] == "outside"
    assert hub.calls[-1]["agent_id"] == ""
    snap = st.snapshot()
    assert any(a["id"] == "b1" and a.get("live_only")
               for a in snap["idle_agents"])
    assert any(a["id"] == "b1" and a.get("live_only")
               for a in snap["live_agents"])
    bad = st.dispatch("outside", "ping", {}, model_kind="think")
    assert bad["ok"] is False and bad["code"] == "model_kind_mismatch"


def test_profile_role_reports_visible_in_role_view(tmp_path):
    st = _state(tmp_path, RecordingHub())
    role = next(r for r in st.snapshot()["roles"] if r["name"] == "research")
    assert role["want_to_do"] == ["调研行业"]
    assert role["can_do"] == ["写摘要"]


# ---------------- 拆单：验图 / 拒收 / 降级 ----------------

def test_split_goal_valid_plan_and_waves(tmp_path):
    st = _state(tmp_path, RecordingHub())
    cat = build_catalog(st.profile, [_live()])
    calls = []

    def planner(prompt, system):
        calls.append(prompt)
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "research", "scan"),
            _node("b", "write", "draft", ["a"]),
        ), ensure_ascii=False)}

    res = split_goal("做一份行业报告", cat, planner)
    assert res["ok"] is True and res["source"] == "llm"
    assert res["verified"]["waves"] == [["a"], ["b"]]
    assert res["plan"]["nodes"][0]["accept"]  # 通用可判定字段被补齐
    assert len(calls) == 1


def test_split_goal_refines_once_then_accepts(tmp_path):
    st = _state(tmp_path, RecordingHub())
    cat = build_catalog(st.profile, [_live()])
    attempts = []

    def planner(prompt, system):
        attempts.append(prompt)
        if len(attempts) == 1:
            return {"ok": True, "text": json.dumps(_plan(
                _node("a", "research", "scan",
                      question="基本面是否合理"),
            ), ensure_ascii=False)}
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "research", "scan"),
        ), ensure_ascii=False)}

    res = split_goal("报告", cat, planner)
    assert res["ok"] is True and res["source"] == "llm"
    assert len(attempts) == 2
    assert "校验错误清单" in attempts[1]
    assert len(res["history"]) == 2


def test_split_goal_rejects_unknown_capability_and_invalid_plan(tmp_path):
    st = _state(tmp_path, RecordingHub())
    cat = build_catalog(st.profile, [_live()])
    attempts = []

    def bad_planner(prompt, system):
        attempts.append(prompt)
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "ghost", "delete"),
        ), ensure_ascii=False)}

    res = split_goal("删库", cat, bad_planner)
    assert res["ok"] is False and res["code"] == "plan_invalid"
    assert res["source"] == "invalid"
    assert len(attempts) == 2
    assert any("ghost/delete" in e for e in res["errors"])


def test_split_goal_planner_unavailable_falls_back_to_single_node(tmp_path):
    st = _state(tmp_path, RecordingHub())
    cat = build_catalog(st.profile, [_live()])

    def degraded(prompt, system):
        return {"ok": False, "degraded": True, "reason": "no api key"}

    res = split_goal("做个摘要", cat, degraded)
    assert res["ok"] is True
    assert res["source"] == "fallback_single_node"
    assert res["degraded"] is True and "no api key" in res["reason"]
    assert len(res["plan"]["nodes"]) == 1
    assert res["plan"]["nodes"][0]["capability"] in ("research", "write", "live_only")


def test_split_goal_needs_capability_and_goal():
    empty = split_goal("目标", [])
    assert empty["ok"] is False and empty["code"] == "no_capability"
    cat = build_catalog(load_profile(str(Path(__file__).resolve().parents[1]
                                          / "config/profiles/debate_stock.yaml")))
    assert split_goal("", cat)["code"] == "bad_request"


# ---------------- 归并 ----------------

def test_merge_results_llm_and_fallback():
    plan = _plan(_node("a", "research", "scan"), _node("b", "write", "draft"))
    rows = {
        "a": {"state": "succeeded", "summary": "扫描完成", "result": {"n": 3}},
        "b": {"state": "failed", "summary": "", "error": "超时"},
    }
    ok = merge_results("目标", plan, rows,
                       merger=lambda p, s: {"ok": True, "text": "最终结论"})
    assert ok["source"] == "llm" and ok["output"] == "最终结论"
    assert ok["degraded"] is False

    bad = merge_results("目标", plan, rows,
                        merger=lambda p, s: {"ok": False, "degraded": True,
                                             "reason": "模型降级"})
    assert bad["source"] == "fallback" and bad["degraded"] is True
    assert "模型降级" in bad["reason"]
    assert "扫描完成" in bad["output"] and "超时" in bad["output"]
    assert "a ·" in bad["output"] and "b ·" in bad["output"]


def test_merge_results_passes_external_agent_final_output():
    plan = _plan(_node("agent", "research_lab/agent", "run"))
    rows = {"agent": {"state": "succeeded",
                      "result": {"final_output": "OK"}}}

    def fail(prompt, system):
        raise AssertionError("外部 Agent 最终文本不应再经过归并模型")

    out = merge_results("目标", plan, rows, merger=fail)
    assert out["source"] == "agent" and out["output"] == "OK"


def test_merge_results_prefers_report_node_markdown():
    plan = _plan(_node("report", "chain_scope/chain_report", "build"))
    rows = {"report": {
        "state": "succeeded", "summary": "报告",
        "result": {"markdown": "# ChainScope · 游戏产业链\n\n结论"},
    }}
    def fail(prompt, system):
        raise AssertionError("有报告官 markdown 时不应再让归并模型重写")

    out = merge_results("目标", plan, rows, merger=fail)
    assert out["source"] == "report_node" and out["degraded"] is False
    assert out["output"].startswith("# ChainScope")


def test_chain_scope_plan_params_wire_dependency_results():
    plan_result = {"chain": "游戏产业链", "plan": {"structure": {"upstream": {}}}}
    upstream_result = {"layer": "upstream", "facts": {"ip_content": {}}}
    synth_result = {"plan": plan_result["plan"], "counts": {}}
    nodes = {
        "scope": {"capability": "chain_scope/chain_orchestrator",
                  "action": "plan", "result": plan_result},
        "up": {"capability": "chain_scope/chain_upstream",
               "action": "research", "result": upstream_result},
        "synth": {"capability": "chain_scope/chain_synth",
                  "action": "synthesize", "result": synth_result},
    }
    up_params = {"industry": "游戏"}
    _inject_chain_scope_params(
        nodes, {"capability": "chain_scope/chain_upstream", "action": "research",
                "depends_on": []}, up_params, "发一个游戏产业链报告")
    assert up_params["chain"] == "游戏产业链"
    assert up_params["layer"] == "upstream"
    assert up_params["plan"] is plan_result

    report_node = {"capability": "chain_scope/chain_report", "action": "build",
                   "depends_on": ["synth"]}
    report_params = {}
    _inject_chain_scope_params(nodes, report_node, report_params,
                               "发一个游戏产业链报告")
    assert report_params["synthesis"] is synth_result


def test_generic_orchestration_params_and_meeting_alias():
    nodes = {"ingest": {"result": {
        "ok": True, "record": {"meeting": {"date": "2026-12-01"}},
        "series": "politburo_econ",
    }}}
    node = {"capability": "meeting/meeting_analyst", "action": "extract"}
    params = {"meeting_series": "中央政治局会议"}
    _inject_generic_orch_params(nodes, node, params, "分析最近一次政治局会议")
    assert params["goal"] == "分析最近一次政治局会议"
    assert params["record"]["meeting"]["date"] == "2026-12-01"
    assert params["series"] == "politburo_econ"
    assert "ok" not in params


def test_generic_injection_keeps_chain_plan_wrapper():
    plan_result = {"ok": True, "chain": "游戏产业链",
                    "plan": {"structure": {"upstream": {}}}}
    nodes = {"scope": {"capability": "chain_scope/chain_orchestrator",
                       "action": "plan", "result": plan_result}}
    synth_node = {"capability": "chain_scope/chain_synth",
                  "action": "synthesize", "depends_on": ["scope"]}
    params = {}
    _inject_chain_scope_params(nodes, synth_node, params,
                               "发一个游戏产业链报告")
    _inject_generic_orch_params(nodes, synth_node, params,
                                "发一个游戏产业链报告")
    # chain synth 要的是 scope 的整份结果，而不是 generic 从顶层抄来的 plan 内层。
    assert params["plan"] is plan_result


def test_orchestration_artifacts_and_report_links(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_ARTIFACT_ROOTS", str(tmp_path))
    report_file = tmp_path / "meeting_signal.png"
    report_file.write_bytes(b"\x89PNG\r\n")
    run = {
        "id": "orch-artifacts", "output": "# Report\n\ncontent",
        "nodes": {"render": {"result": {"png": str(report_file)}}},
    }
    st = _state(tmp_path, RecordingHub())
    arts = st._orchestration_artifacts(run)
    assert arts[0]["label"] == "下载报告"
    assert arts[0]["href"].endswith("/report?app=t")
    assert any(a["name"] == "meeting_signal.png"
               and a["href"].endswith("/artifact?app=t&index=0") for a in arts)
    assert st._orchestration_artifact_files(run)[0][2] == report_file.resolve()


def test_execution_log_includes_node_cost_and_result(tmp_path):
    st = _state(tmp_path, RecordingHub())
    run = {
        "id": "orch-log", "goal": "跑一个任务", "state": "succeeded",
        "round": "round-log", "plan_source": "llm",
        "nodes": {"n1": {
            "capability": "meeting/meeting_planner", "action": "plan",
            "state": "succeeded", "agent_id": "agent-meeting",
            "task_id": "t1", "result": {"ok": True}, "summary": "plan ok",
        }},
        "merge": {"source": "report_node", "degraded": False},
        "output": "# report",
    }
    round_cost = {
        "total": 0.0123, "calls": 1, "currency": "CNY",
        "by_task": {"t1": {"total": 0.0123, "calls": 1}},
    }
    text = st._format_execution_log(run, round_cost)
    assert "执行日志" in text and "n1" in text
    assert "¥0.0123" in text and "plan ok" in text


# ---------------- 模板直派 / 无模板分波执行 ----------------

def test_template_path_dispatches_directly_without_split(tmp_path):
    hub = RecordingHub()
    st = _state(tmp_path, hub)
    res = st.orchestrate("", template_id="tpl", params={"topic": "铜"})
    assert res["ok"] is True and res["mode"] == "template"
    assert len(hub.calls) == 1
    call = hub.calls[0]
    assert call["capability"] == "write" and call["action"] == "draft"
    assert call["params"]["mode"] == "fast"  # 模板默认参数
    assert call["params"]["topic"] == "铜"   # 调用覆盖/补充
    assert call["params"]["_app"] == "t"
    # 模板路径不产生编排 run
    assert st.snapshot()["orchestrations"] == []

    missing = st.orchestrate("x", template_id="nope")
    assert missing["ok"] is False and missing["code"] == "template_missing"


def test_template_less_flow_splits_dispatches_waves_and_merges(tmp_path):
    hub = RecordingHub(auto_complete=False)
    st = _state(tmp_path, hub)

    def planner(prompt, system):
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "research", "scan"),
            _node("b", "write", "draft", ["a"]),
        ), ensure_ascii=False)}

    res = st.orchestrate("行业报告", params={"topic": "光伏"}, planner=planner,
                         merger=lambda p, s: {"ok": True, "text": "最终结论"},
                         wait=False, poll_interval=0.02, timeout_s=5,
                         idempotency_key="goal-1")
    assert res["ok"] is True and res["mode"] == "template_less"
    run_id = res["run"]["id"]
    # 第一波只派出 a
    _wait_until(lambda: "t1" in hub.tasks)
    assert hub.calls[0]["capability"] == "research"
    assert hub.calls[0]["action"] == "scan"
    assert len(hub.calls) == 1
    p1 = hub.calls[0]["params"]
    assert p1["topic"] == "光伏"
    assert p1["_node"] == "a" and p1["_orchestrate"] == run_id
    assert p1["_round"] == res["run"]["round"] and p1["_app"] == "t"
    assert hub.calls[0]["idempotency_key"] == f"{run_id}:a"

    hub.finish("t1", "succeeded", {"summary": "扫描完成"})
    # a 完成后才派 b
    _wait_until(lambda: "t2" in hub.tasks)
    assert hub.calls[1]["capability"] == "write" and len(hub.calls) == 2
    p2 = hub.calls[1]["params"]
    assert p2["_node"] == "b" and p2["_orchestrate"] == run_id
    assert p2["_round"] == p1["_round"]
    hub.finish("t2", "succeeded", {"summary": "成稿完成"})

    _wait_until(lambda: st.orchestration(run_id)["run"]["state"] == "succeeded")
    run = st.orchestration(run_id)["run"]
    assert run["output"] == "最终结论"
    assert run["merge"]["source"] == "llm"
    assert all(n["state"] == "succeeded" for n in run["nodes"].values())
    assert run["nodes"]["a"]["summary"] == "扫描完成"
    assert run["plan_source"] == "llm"

    # 同一 idempotency_key 重放返回同一 run，不再派新任务
    replay = st.orchestrate("行业报告", planner=planner, idempotency_key="goal-1")
    assert replay["ok"] is True and replay["idempotent"] is True
    assert replay["run"]["id"] == run_id and len(hub.calls) == 2

    # 状态落盘，重开 PanelState 仍可读回
    st2 = _state(tmp_path, hub)
    assert st2.orchestration(run_id)["run"]["state"] == "succeeded"


def test_template_less_hub_offline_saves_planned_run(tmp_path):
    hub = RecordingHub(online=False)
    st = _state(tmp_path, hub)

    def planner(prompt, system):
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "research", "scan"),
        ), ensure_ascii=False)}

    res = st.orchestrate("巡检", planner=planner, wait=True,
                         poll_interval=0.01, timeout_s=0.3)
    run_id = res["run"]["id"]
    _wait_until(lambda: st.orchestration(run_id)["run"]["state"] == "planned")
    run = st.orchestration(run_id)["run"]
    assert "Hub 离线" in run["note"]
    assert hub.calls == []


def test_template_less_merge_fallback_when_merger_fails(tmp_path):
    hub = RecordingHub(auto_complete=True)
    st = _state(tmp_path, hub)

    def planner(prompt, system):
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "research", "scan"),
        ), ensure_ascii=False)}

    res = st.orchestrate(
        "目标", planner=planner,
        merger=lambda p, s: {"ok": False, "degraded": True, "reason": "无归并模型"},
        wait=True, poll_interval=0.01, timeout_s=2)
    assert res["ok"] is True
    run = res["run"]
    assert run["state"] == "succeeded"
    assert run["merge"]["source"] == "fallback"
    assert "无归并模型" in run["merge"]["reason"]
    assert "research/scan ok" in run["output"]


def test_template_less_partial_and_dependency_skip(tmp_path):
    hub = RecordingHub(auto_complete=False)
    st = _state(tmp_path, hub)

    def planner(prompt, system):
        return {"ok": True, "text": json.dumps(_plan(
            _node("a", "research", "scan"),
            _node("b", "write", "draft", ["a"]),
        ), ensure_ascii=False)}

    res = st.orchestrate("目标", planner=planner,
                         merger=lambda p, s: {"ok": True, "text": "部分"},
                         wait=False, poll_interval=0.01, timeout_s=1)
    run_id = res["run"]["id"]
    _wait_until(lambda: "t1" in hub.tasks)
    hub.finish("t1", "failed", error={"message": "扫描失败"})
    _wait_until(lambda: st.orchestration(run_id)["run"]["state"] in
                ("partial", "failed"))
    run = st.orchestration(run_id)["run"]
    assert run["nodes"]["a"]["state"] == "failed"
    assert run["nodes"]["b"]["state"] == "skipped"
    assert "依赖未成功" in run["nodes"]["b"]["error"]
    assert run["state"] == "failed"
    assert len(hub.calls) == 1


# ---------------- 面板状态持久化 / 幂等 ----------------

def test_panel_claim_and_dispatch_rollback_on_persist_failure(tmp_path, monkeypatch):
    hub = RecordingHub()
    st = _state(tmp_path, hub)

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(st, "_save_state", boom)
    res = st.claim("research", "a1")
    assert res["ok"] is False and res["code"] == "state_persist_failed"
    assert st.snapshot()["roles"][0]["claim"] is None

    res = st.dispatch("research", "scan", {"x": 1}, idempotency_key="k-fail")
    assert res["ok"] is False and res["code"] == "state_persist_failed"
    assert res["idempotency_key"] == "k-fail"
    assert st.snapshot()["tasks"] == []

    # 释放同样回滚
    st2 = _state(tmp_path, hub)
    assert st2.claim("research", "a1")["ok"] is True
    monkeypatch.setattr(st2, "_save_state", boom)
    rel = st2.release("research")
    assert rel["ok"] is False and rel["code"] == "state_persist_failed"
    assert st2.snapshot()["roles"][0]["claim"] is not None


def test_panel_dispatch_idempotency_and_state_reload(tmp_path):
    hub = RecordingHub(auto_complete=True)
    st = _state(tmp_path, hub)
    a = st.dispatch("research", "scan", {"x": 1}, idempotency_key="same")
    b = st.dispatch("research", "scan", {"x": 1}, idempotency_key="same")
    assert a["ok"] and b["ok"] and b.get("idempotent") is True
    assert a["task"]["id"] == b["task"]["id"]
    assert len(hub.calls) == 1
    assert hub.calls[0]["idempotency_key"] == "same"
    st2 = _state(tmp_path, hub)
    snap = st2.snapshot()
    assert len(snap["tasks"]) == 1
    assert snap["tasks"][0]["idempotency_key"] == "same"
    # 重放已落盘的幂等键也不再提交 Hub
    c = st2.dispatch("research", "scan", {"x": 1}, idempotency_key="same")
    assert c.get("idempotent") is True and len(hub.calls) == 1


def test_create_role_persists_reports_and_rejects_bad_profile(tmp_path):
    hub = RecordingHub()
    st = _state(tmp_path, hub)
    res = st.create_role({"name": "helper", "agent": "a1", "actions": ["help"],
                          "want_to_do": "整理, 归档", "can_do": ["回复"]})
    assert res["ok"] is True
    role = st.profile.roles["helper"]
    assert role.want_to_do == ["整理", "归档"]
    assert role.can_do == ["回复"]
    assert "helper" in st.profile.agents["a1"].roles
    # 临时角色写进 overlay，不动原 YAML
    assert "helper" in st._overlay_file().read_text(encoding="utf-8")
    assert "helper" not in Path(st.profile_path).read_text(encoding="utf-8")

    bad = st.create_role({"name": "bad", "agent": "a1", "actions": ["x"],
                          "model": "no-such-model"})
    assert bad["ok"] is False and bad["code"] == "profile_invalid"
    assert "bad" not in st.profile.roles


# ---------------- HTTP 路由 ----------------

def _http(url, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_panel_server_catalog_orchestration_and_idempotent_dispatch(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    srv = PanelServer(profile_path=str(src),
                      state_path=str(tmp_path / "s.json"),
                      host="127.0.0.1", port=0, require_token=False)
    srv.start_background()
    try:
        code, data = _http(srv.url + "/api/catalog")
        assert code == 200 and data["ok"] is True
        assert data["dispatchable_actions"]

        code, data = _http(srv.url + "/api/orchestrations")
        assert code == 200 and data["orchestrations"] == []

        code, data = _http(srv.url + "/api/dispatch", "POST", {
            "role": "research", "action": "scan",
            "params": {"x": 1}, "idempotency_key": "http-1"})
        assert code == 200 and data["ok"] is True
        code2, data2 = _http(srv.url + "/api/dispatch", "POST", {
            "role": "research", "action": "scan",
            "params": {"x": 1}, "idempotency_key": "http-1"})
        assert code2 == 200 and data2.get("idempotent") is True
        assert data2["task"]["id"] == data["task"]["id"]

        code, data = _http(srv.url + "/api/orchestrate", "POST", {
            "template_id": "tpl", "params": {"topic": "x"}})
        assert code == 200 and data["mode"] == "template"

        code, data = _http(srv.url + "/api/orchestrate", "POST",
                           {"template_id": "missing"})
        assert code == 409 and data["code"] == "template_missing"

        code, data = _http(srv.url + "/api/orchestration/none")
        assert code == 404
    finally:
        srv.stop()
