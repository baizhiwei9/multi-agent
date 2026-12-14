import threading
import time

import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import CoordinatorAgent
from multi_agent.dbmanager import DBClient, DBManager
from multi_agent.pipelines import PIPELINES
from multi_agent.server import HubServer

TOKEN = "wave-token"

#: 同时在跑的 handler 数（证明重叠，而不是只看墙钟）
CONC = {"cur": 0, "max": 0, "lock": threading.Lock()}


def _wave(concurrency, extra=None, sec=0.3):
    steps = [
        {"name": n, "capability": "slow", "action": "run",
         "params": {"sec": sec, "tag": n}}
        for n in ("a", "b", "c")
    ]
    steps.extend(extra or [])
    spec = {"name": "wave", "steps": steps}
    if concurrency is not None:
        spec["concurrency"] = concurrency
    return spec


@pytest.fixture
def stack():
    CONC["cur"] = CONC["max"] = 0
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()

    dbm = DBManager(":memory:")
    rt_db = AgentRuntime(srv.url, "db-manager",
                         [{"name": "db", "actions": list(DBManager.ACTIONS)}],
                         token=TOKEN, concurrency=4, poll_wait=1)
    dbm.attach(rt_db)
    rt_db.start()

    rt = AgentRuntime(srv.url, "slow-agent",
                      [{"name": "slow", "actions": ["run", "boom"]}],
                      token=TOKEN, concurrency=4, poll_wait=1)

    def _run(p, c):
        with CONC["lock"]:
            CONC["cur"] += 1
            CONC["max"] = max(CONC["max"], CONC["cur"])
        try:
            time.sleep(float(p.get("sec") or 0))
            return {"tag": p.get("tag"), "v": p.get("v")}
        finally:
            with CONC["lock"]:
                CONC["cur"] -= 1

    def _boom(p, c):
        raise RuntimeError("boom")

    rt.add_handler("slow", "run", _run)
    rt.add_handler("slow", "boom", _boom)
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


def _run_wave(ca, params=None):
    t0 = time.time()
    run = ca.coord.start("wave", params or {})
    snap = ca.coord.wait(run["run_id"], timeout=25)
    return snap, time.time() - t0


def test_parallel_wave_overlaps(stack):
    """concurrency=3 → 三个各 0.3s 的独立步骤应重叠，且比串行明显快。

    墙钟不用绝对阈值（原先 `wall < 0.8s` 在慢/负载高的 runner 上会误报：
    三个 0.3s 的步骤，实测 0.84s 即挂、重跑又过）。改成同一台机器上先跑一遍
    串行当基线再比——机器再慢，串行也要多付两次 0.3s。真正证明"重叠"的是
    CONC["max"]（handler 里实时计数），墙钟只作辅助。
    """
    _, ca = stack
    PIPELINES["wave"] = _wave(1)
    serial_snap, serial_wall = _run_wave(ca)
    assert serial_snap["state"] == "succeeded"
    assert CONC["max"] == 1, f"基线应串行，实测同时 {CONC['max']} 个"
    PIPELINES["wave"] = _wave(3)
    snap, wall = _run_wave(ca)
    assert snap["state"] == "succeeded"
    assert all(snap["steps"][n]["state"] == "succeeded" for n in ("a", "b", "c"))
    assert CONC["max"] == 3, f"同时只跑了 {CONC['max']} 个，未真正并行"
    print(f"[并行] wall={wall:.2f}s 串行基线={serial_wall:.2f}s 同时最多={CONC['max']} 个")
    assert wall < serial_wall * 0.9, (
        f"并行没有变快：并行 {wall:.2f}s vs 串行 {serial_wall:.2f}s")


def test_default_stays_serial(stack):
    """不配 concurrency 时与旧行为一致（默认 1），用于零风险迁移。"""
    _, ca = stack
    PIPELINES["wave"] = _wave(None)
    snap, wall = _run_wave(ca)
    assert snap["state"] == "succeeded"
    assert CONC["max"] == 1, f"默认不该并行，实测同时 {CONC['max']} 个"
    print(f"[串行] wall={wall:.2f}s 同时最多={CONC['max']} 个")
    assert wall > 0.8, f"默认应串行，实测 {wall:.2f}s"


def test_refs_guard_defers_same_wave(stack):
    """d 没声明 depends_on 但参数引用 ${steps.a...}：不得与 a 同波提交，且要读到真值。"""
    _, ca = stack
    extra = [{"name": "d", "capability": "slow", "action": "run",
              "params": {"sec": 0.0, "tag": "d", "v": "${steps.a.result.tag}"}}]
    PIPELINES["wave"] = _wave(3, extra=extra)
    snap, wall = _run_wave(ca)
    assert snap["state"] == "succeeded"
    assert snap["steps"]["d"]["result"]["v"] == "a", snap["steps"]["d"]


def test_refs_to_skipped_step_are_settled(stack):
    """被跳过的步骤也算「落定」：引用它的 run_on_skipped 步骤要能跑。

    回归 #128：引用守卫原先拿启动时的 ctx 快照判断"已落定"，运行期才被
    `when` 跳过的步骤永远不在快照里，引用它的步骤最后按 deadlock 收成
    skipped（game_server 的 log/report 就挂在这条路径上）。
    """
    _, ca = stack
    steps = [
        {"name": "gate", "capability": "slow", "action": "run",
         "params": {"sec": 0.0, "tag": "gate", "v": False}},
        {"name": "plan", "capability": "slow", "action": "run",
         "params": {"sec": 0.0, "tag": "plan"},
         "depends_on": ["gate"],
         "when": {"step": "gate", "path": "result.v", "op": "eq", "value": True}},
        {"name": "report", "capability": "slow", "action": "run",
         "params": {"sec": 0.0, "tag": "${steps.gate.result.tag}",
                    "v": "${steps.plan.result.tag}"},
         "depends_on": ["plan"], "run_on_skipped": True},
    ]
    PIPELINES["wave"] = {"name": "wave", "steps": steps, "concurrency": 3}
    snap, _ = _run_wave(ca)
    assert snap["steps"]["plan"]["state"] == "skipped", snap["steps"]["plan"]
    assert snap["steps"]["report"]["state"] == "succeeded", snap["steps"]["report"]
    assert snap["steps"]["report"]["result"]["tag"] == "gate"


def test_failure_still_propagates(stack):
    """并行不改变失败语义：失败步骤的下游被跳为 upstream_failed。"""
    _, ca = stack
    extra = [{"name": "boom", "capability": "slow", "action": "boom", "params": {}},
             {"name": "after", "capability": "slow", "action": "run",
              "params": {"sec": 0.0}, "depends_on": ["boom"]}]
    PIPELINES["wave"] = _wave(3, extra=extra)
    snap, _ = _run_wave(ca)
    assert snap["state"] == "failed"
    assert snap["steps"]["boom"]["state"] == "failed"
    assert snap["steps"]["after"]["state"] == "skipped"