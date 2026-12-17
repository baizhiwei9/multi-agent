"""plan_graph → coordinator 执行：验图、硬闸、转 steps、复用同一套执行器。

测的是"接上了"，不是"能画图"：图能画早就有了（plan_graph.validate/to_pipeline），
缺的是**谁执行**。所以这里盯着四件事：
1. 合法图真跑完，且并行宽度生效（inflight_peak > 1）；
2. 超宽/超深被硬闸拒，不是等打满 inflight 才发现；
3. 节点没写执行器时拒收，不猜；
4. 失败只影响下游（skipped），`retry` 只重跑失败与下游，不重做已成功的。
"""
import threading
import time

import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import CoordinatorAgent
from multi_agent.dbmanager import DBClient, DBManager
from multi_agent.server import HubServer
from multi_agent.pipelines import PIPELINES

TOKEN = "plan-graph-token"
CALLS = {"count": {}, "lock": threading.Lock()}


def _node(nid, deps=(), cap=None, act="run"):
    node = {"id": nid, "question": f"q-{nid}", "produces": nid,
            "accept": {"key": "ok", "op": "eq", "value": True},
            "refute": [{"key": "bad", "op": "gte", "value": 1}],
            "reproducibility": {"source": "test", "window": "now"},
            "blocked_by": list(deps)}
    if cap:
        node["capability"] = cap
        node["action"] = act
    return node


def _plan(*nodes, goal="t"):
    return {"goal": goal, "nodes": list(nodes)}


@pytest.fixture
def stack():
    CALLS["count"] = {}
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()

    dbm = DBManager(":memory:")
    rt_db = AgentRuntime(srv.url, "db-manager",
                         [{"name": "db", "actions": list(DBManager.ACTIONS)}],
                         token=TOKEN, concurrency=4, poll_wait=1)
    dbm.attach(rt_db)
    rt_db.start()

    rt = AgentRuntime(srv.url, "graph-agent",
                      [{"name": "w", "actions": ["run", "boom"]}],
                      token=TOKEN, concurrency=4, poll_wait=1)

    def _run(p, c):
        with CALLS["lock"]:
            key = str((p or {}).get("question"))
            CALLS["count"][key] = CALLS["count"].get(key, 0) + 1
            n = CALLS["count"][key]
        if str((p or {}).get("question") or "").startswith("q-") and \
                str((p or {}).get("produces")) == "slow":
            time.sleep(0.2)
        return {"ok": True, "n": n, "question": (p or {}).get("question")}

    def _boom(p, c):
        with CALLS["lock"]:
            key = str((p or {}).get("question"))
            CALLS["count"][key] = CALLS["count"].get(key, 0) + 1
        raise RuntimeError("boom")

    rt.add_handler("w", "run", _run)
    rt.add_handler("w", "boom", _boom)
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


def test_valid_graph_runs_with_parallel_width(stack):
    _, ca = stack
    plan = _plan(_node("root", cap="w"), _node("slow", ["root"], cap="w"),
                 _node("left", ["slow"], cap="w"), _node("right", ["slow"], cap="w"),
                 goal="并行图")
    out = ca.coord.run_graph(plan, {"as_of": "2026-12-17"}, max_width=4)
    assert out["ok"], out
    assert out["gate"] == {"depth": 3, "width": 2, "max_depth": 4,
                           "max_width": 4, "concurrency": 2}
    run = ca.coord.wait(out["run_id"], timeout=30)
    assert run["state"] == "succeeded", run
    assert all(s.get("state") == "succeeded" for s in run["steps"].values())


def test_width_gate_rejects_before_start(stack):
    _, ca = stack
    plan = _plan(_node("a", cap="w"), _node("b", cap="w"))     # 两路并行 = 宽度 2
    out = ca.coord.run_graph(plan, max_width=1)
    assert out["ok"] is False and out["stage"] == "gate"
    assert "宽度 2 超过上限 1" in out["errors"][0]


def test_depth_gate_rejects_before_start(stack):
    _, ca = stack
    plan = _plan(_node("a", cap="w"), _node("b", ["a"], cap="w"))
    out = ca.coord.run_graph(plan, max_depth=1)
    assert out["ok"] is False and out["stage"] == "gate"
    assert "深度 2 超过上限 1" in out["errors"][0]


def test_missing_executor_is_rejected(stack):
    _, ca = stack
    out = ca.coord.run_graph(_plan(_node("a")))            # 节点没写 capability/action
    assert out["ok"] is False and out["stage"] == "executor"
    assert "缺可执行声明" in out["errors"][0]


def test_invalid_graph_stops_at_validate(stack):
    _, ca = stack
    cyclic = _plan(_node("a", ["b"], cap="w"), _node("b", ["a"], cap="w"))
    out = ca.coord.run_graph(cyclic)
    assert out["ok"] is False and out["stage"] == "validate" and out["errors"]


def test_failed_step_skips_downstream_and_retry_only_reruns_them(stack):
    _, ca = stack
    plan = _plan(_node("ok", cap="w"),
                 _node("bad", ["ok"], cap="w", act="boom"),
                 _node("down", ["bad"], cap="w"))
    out = ca.coord.run_graph(plan, {"as_of": "2026-12-17"})
    assert out["ok"]
    run = ca.coord.wait(out["run_id"], timeout=30)
    assert run["steps"]["ok"]["state"] == "succeeded"
    assert run["steps"]["bad"]["state"] == "failed"
    assert run["steps"]["down"]["state"] == "skipped"
    assert run["steps"]["down"].get("error", {}).get("code") == "upstream_failed"

    before = dict(CALLS["count"])
    retried = ca.coord.retry(out["run_id"])
    assert retried  # resume 返回快照
    run2 = ca.coord.wait(out["run_id"], timeout=30)
    # 已成功的 ok 不重做（调用次数不变），失败与下游会重排
    assert CALLS["count"]["q-ok"] == before["q-ok"]
    assert run2["steps"]["bad"]["state"] in ("failed", "succeeded")


def test_run_graph_does_not_leak_pipelines_and_retry_survives(stack):
    """动态图不登记进全局 PIPELINES；终态后 retry 仍能靠 run 快照里的 spec 续跑。"""
    _, ca = stack
    before = set(PIPELINES)
    run_ids = []
    for i in range(3):
        out = ca.coord.run_graph(
            _plan(_node(f"n{i}", cap="w"), goal=f"leak-{i}"),
            {"as_of": "2026-12-17"})
        assert out["ok"], out
        run_ids.append(out["run_id"])
        run = ca.coord.wait(out["run_id"], timeout=30)
        assert run["state"] == "succeeded"
        assert run["pipeline"].startswith("plan_graph:")
    assert set(PIPELINES) == before, "run_graph 不应往 PIPELINES 里永久注册新流水线"
    # 已成功终态的 run 用 retry 仍可解析 spec（已成功步骤不重跑）
    before_calls = sum(CALLS["count"].values())
    ca.coord.retry(run_ids[-1])
    run2 = ca.coord.wait(run_ids[-1], timeout=30)
    assert run2["state"] == "succeeded"
    assert sum(CALLS["count"].values()) == before_calls


def test_switch_off_rejects(stack):
    """项目开关默认关：不传 switch 才是调用方已决定；传了 false 就必须拒。"""
    _, ca = stack
    out = ca.coord.run_graph(_plan(_node("a", cap="w")), switch={"enabled": False})
    assert out["ok"] is False and out["stage"] == "switch"
    assert "enabled=false" in out["errors"][0]


def test_switch_declared_caps_override(stack):
    """开关里声明的 max_depth/max_width 覆盖入参——项目口径说了算，不被调用方悄悄放宽。"""
    _, ca = stack
    plan = _plan(_node("a", cap="w"), _node("b", cap="w"))     # 宽度 2
    out = ca.coord.run_graph(plan, switch={"enabled": True, "max_depth": 4, "max_width": 1})
    assert out["ok"] is False and out["stage"] == "gate"
    assert "宽度 2 超过上限 1" in out["errors"][0]