"""日志官测试：采集 → 台账 → 三件产物，以及"不被模型绑架"的边界。

核心断言：
1. 显式遗憾、上游结果缺口、步骤失败/跳过/降级都能被采到，并按 gap/dev/opt 归类；
2. 台账跨 run 累积：同指纹只累加 seen，不重复建条目；关单后复现要重新打开；
3. 每次 record 都落 logger_log.md + pipeline_map.png（调用框架图）+ backlog.json；
4. 默认 0 token；显式 llm=true 才走 llm/chat 的 logger 档，失败只标注不阻断；
5. Coordinator 的 with_run_state 注入只含状态、不含结果正文。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from multi_agent.coordinator import Coordinator
from multi_agent.integrations import logger as LOG
from multi_agent.observability.pipeline_map import build_graph
from multi_agent.projects import REGISTRY
from multi_agent.projects.trade.futures_balance import DEBATE_PIPELINE


def _map_supported() -> bool:
    """Pillow + 中文字体都在，才可能出调用框架图。"""
    import importlib.util

    if importlib.util.find_spec("PIL") is None:
        return False
    try:
        from multi_agent.observability.flow import _font_path

        _font_path()
    except Exception:  # noqa: BLE001 - 缺字体就是"画不了"，不是测试失败
        return False
    return True


def _run(**over):
    run = {
        "run_id": "r_test1",
        "pipeline": "game_server_release",
        "state": "degraded",
        "steps": [
            {"name": "intake", "capability": "producer", "action": "intake",
             "state": "succeeded", "depends_on": []},
            {"name": "audit", "capability": "auditor", "action": "code",
             "state": "succeeded", "depends_on": ["intake"], "degraded": True,
             "degraded_reason": "DataHub 没有 game_economy 序列"},
            {"name": "gate", "capability": "server_risk", "action": "gate",
             "state": "skipped", "depends_on": ["audit"],
             "error": {"code": "upstream_failed", "message": "上游失败"}},
            {"name": "log", "capability": "logger", "action": "record",
             "state": "running", "depends_on": ["gate"]},
        ],
        "warnings": [{"step": "audit", "reason": "DataHub 缺 game_economy 表"}],
    }
    run.update(over)
    return run


# ───────────────────────────────────────────── 采集与归类
def test_record_harvests_explicit_parts_and_run(tmp_path):
    res = LOG.record({
        "out_dir": str(tmp_path), "project": "game-server",
        "regrets": [{"category": "dev", "subject": "接入 DataHub 游戏经济指标",
                     "next_action": "加一条 EDB 序列"},
                    "发布报告补充回放耗时分解"],
        "parts": {"audit": {"data_ok": False, "gap": "缺 game_economy.inflation"},
                  "pack": {"truncated": True, "chars": 9000, "chars_limit": 6000}},
        "_run": _run(),
    })
    assert res["ok"] is True
    assert res["counts"]["new"] == res["counts"]["open"] == 7
    assert res["by_category"]["gap"] >= 4        # 数据缺口 + 降级 + 跳过 + 告警
    assert res["by_category"]["dev"] == 2        # 两条显式提交（没给类别的按关键词落到 dev）
    assert res["by_category"]["opt"] == 1        # pack 被截断
    subjects = " ".join(i["subject"] for i in res["items"])
    assert "DataHub" in subjects and "跳过" in subjects

    md = Path(res["files"]["log"]).read_text(encoding="utf-8")
    for section in ("# 日志官记录", "## 下次请优先补齐", "## 本次新增",
                    "数据 / 能力缺口", "可继续开发", "可继续优化", "## 统计"):
        assert section in md
    assert Path(res["files"]["backlog"]).exists()
    if _map_supported():
        assert Path(res["files"]["map"]).exists()
        assert Path(res["files"]["map"]).stat().st_size > 5000
    else:                      # CI 若没装 Pillow：不许假装画过，日志要明说
        assert res["map"]["ok"] is False
        assert "调用框架图未生成" in md


def test_backlog_accumulates_across_runs_without_duplicates(tmp_path):
    params = {"out_dir": str(tmp_path), "_run": _run()}
    first = LOG.record(dict(params))
    second = LOG.record(dict(params))
    assert first["counts"]["new"] > 0
    assert second["counts"]["new"] == 0
    assert second["counts"]["seen"] == first["counts"]["open"]
    assert second["counts"]["total"] == first["counts"]["total"]

    backlog = json.loads((tmp_path / "logger_backlog.json").read_text(encoding="utf-8"))
    assert len(backlog["items"]) == first["counts"]["total"]
    assert all(i["seen"] == 2 for i in backlog["items"] if i["source"].startswith(("step:", "field:")))


def test_resolve_closes_and_reopen_on_regression(tmp_path):
    params = {"out_dir": str(tmp_path)}
    res = LOG.record({**params, "regrets": [{"category": "gap", "subject": "缺 A 序列"}]})
    item_id = res["items"][0]["id"]

    closed = LOG.resolve({**params, "ids": [item_id], "by": "补齐 A 序列后复核"})
    assert closed["ok"] is True and closed["closed"] == 1
    assert LOG.status(params)["counts"]["open"] == 0

    again = LOG.record({**params, "regrets": [{"category": "gap", "subject": "缺 A 序列"}]})
    assert again["counts"]["reopened"] == 1
    assert again["counts"]["open"] == 1
    md = Path(again["files"]["log"]).read_text(encoding="utf-8")
    assert "## 复发（曾关单，本轮又出现）" in md


def test_status_and_unknown_action(tmp_path):
    LOG.record({"out_dir": str(tmp_path), "regrets": ["DataHub 取不到 X"]})
    st = LOG.status({"out_dir": str(tmp_path)})
    assert st["counts"]["open"] == 1 and st["items"][0]["category"] == "gap"
    with pytest.raises(ValueError):
        LOG.run_action("nope", {"out_dir": str(tmp_path)})


# ───────────────────────────────────────────── 调用框架图
def test_pipeline_map_graph_orders_by_dependency():
    graph = build_graph(_run())
    nodes = {n["name"]: n for n in graph["nodes"]}
    assert nodes["intake"]["level"] == 0
    assert nodes["audit"]["level"] == 1
    assert nodes["gate"]["level"] == 2
    assert nodes["log"]["level"] == 3
    assert {"from": "audit", "to": "gate"} in graph["edges"]


# ───────────────────────────────────────────── 中档模型：默认不烧 token
class _FakeClient:
    def __init__(self, text="1) 先补 X\n2) 重复出现的是数据缺口"):
        self.text = text
        self.calls = []

    def submit(self, capability, action, params=None, **kw):
        self.calls.append((capability, action, params))
        return {"state": "succeeded", "result": {"text": self.text}}


def test_llm_polish_is_opt_in_and_uses_logger_profile(tmp_path):
    plain = LOG.record({"out_dir": str(tmp_path), "regrets": ["缺 X"]})
    assert plain["llm"]["ok"] is False
    assert "模型归纳" not in Path(plain["files"]["log"]).read_text(encoding="utf-8")

    fake = _FakeClient()
    res = LOG.record({"out_dir": str(tmp_path), "regrets": ["缺 X"], "llm": True}, client=fake)
    assert res["llm"]["ok"] is True
    cap, action, params = fake.calls[0]
    assert (cap, action) == ("llm", "chat")
    assert params["profile"] == "logger"          # 中档档位，不是 debate
    md = Path(res["files"]["log"]).read_text(encoding="utf-8")
    assert "## 模型归纳（中档模型 · logger 档）" in md
    assert "先补 X" in md


def test_llm_failure_never_blocks_the_log(tmp_path):
    class Broken:
        def submit(self, *a, **k):
            raise RuntimeError("hub down")

    res = LOG.record({"out_dir": str(tmp_path), "regrets": ["缺 X"], "llm": True},
                     client=Broken())
    assert res["llm"]["ok"] is False
    assert "模型归纳未完成" in Path(res["files"]["log"]).read_text(encoding="utf-8")


# ───────────────────────────────────────────── TCP：命令走线缆，不走模型
def test_record_command_works_over_tcp(tmp_path):
    """日志官是普通 Worker：Hub 用 TCP 派 `logger/record`，不经过任何模型会话。"""
    from multi_agent.hub import Hub
    from multi_agent.router import CapabilityRouter
    from multi_agent.tcp import TCPClient, TCPHubServer

    token = "tcp-logger"
    hub = Hub(db_path=":memory:", ttl_s=120)
    srv = TCPHubServer(hub, host="127.0.0.1", port=0, token=token)
    srv.start_background()
    stop = threading.Event()
    agent = TCPClient("127.0.0.1", srv.port, token=token)
    agent.call("hub.register", {
        "agent_id": "logger-tcp",
        "roles": [{"name": "logger", "actions": ["record", "status", "resolve"]}],
        "labels": {"agent_id": "logger-tcp"}, "ttl_s": 120})

    def loop():
        while not stop.is_set():
            try:
                msg = agent.call("hub.inbox", {"agent_id": "logger-tcp", "wait": 0.3},
                                 timeout=5)
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
                continue
            if not msg:
                continue
            try:
                result = LOG.run_action(msg["action"], msg.get("params") or {})
                agent.call("hub.result", {"task_id": msg["task_id"],
                                          "agent_id": "logger-tcp",
                                          "ok": True, "result": result})
            except Exception as exc:  # noqa: BLE001
                agent.call("hub.result", {"task_id": msg["task_id"],
                                          "agent_id": "logger-tcp", "ok": False,
                                          "error": {"code": "err", "message": str(exc)}})

    threading.Thread(target=loop, daemon=True).start()
    time.sleep(0.4)
    caller = TCPClient("127.0.0.1", srv.port, token=token)
    try:
        router = CapabilityRouter(caller)
        snap = router.submit("logger", "record",
                             {"out_dir": str(tmp_path),
                              "regrets": ["DataHub 取不到 X"],
                              "_run": {"run_id": "r_tcp", "pipeline": "p",
                                       "steps": [
                                           {"name": "supervisor", "capability": "supervisor",
                                            "action": "ledger", "state": "succeeded",
                                            "depends_on": []},
                                           {"name": "log", "capability": "logger",
                                            "action": "record", "state": "running",
                                            "depends_on": ["supervisor"]}]}},
                             wait=True, timeout_s=20)
        assert snap["state"] == "succeeded", snap
        res = snap["result"]
        assert res["ok"] is True and Path(res["files"]["log"]).exists()
        if _map_supported():
            assert Path(res["files"]["map"]).exists()

        st = router.submit("logger", "status", {"out_dir": str(tmp_path)},
                           wait=True, timeout_s=20)
        assert st["result"]["counts"]["open"] == 1
    finally:
        stop.set()
        caller.close()
        agent.close()
        srv.stop()


def test_missing_pillow_is_reported_not_faked(tmp_path, monkeypatch):
    """没装 Pillow 时：图可以不画，但日志必须写清楚"未生成"，不能给个假路径。"""
    from multi_agent.observability import pipeline_map as PM

    monkeypatch.setattr(PM, "Image", None)
    res = LOG.record({"out_dir": str(tmp_path), "regrets": ["缺 X"], "_run": _run()})
    assert res["map"]["ok"] is False
    md = Path(res["files"]["log"]).read_text(encoding="utf-8")
    assert "调用框架图未生成" in md
    assert not Path(res["files"]["map"]).exists()


# ───────────────────────────────────────────── 角色与流水线接线
def test_logger_role_registered():
    p = REGISTRY.get("logger")
    assert p.capability == "logger"
    assert set(p.actions) == {"record", "status", "resolve"}


def test_logger_sits_between_supervisor_and_reporter():
    game = {s["name"]: s for s in REGISTRY.get("game-server").pipeline["steps"]}
    assert game["log"]["depends_on"] == ["ledger"]
    assert game["report"]["depends_on"] == ["ledger", "test_plan", "log"]
    assert game["log"]["with_run_state"] is True

    debate = {s["name"]: s for s in DEBATE_PIPELINE["steps"]}
    names = [s["name"] for s in DEBATE_PIPELINE["steps"]]
    assert names.index("supervisor_ledger") < names.index("log") < names.index("report")
    assert debate["log"]["capability"] == "logger"
    assert debate["report"]["depends_on"] == ["supervisor_ledger", "log"]


def test_coordinator_run_context_has_state_but_no_payload():
    co = Coordinator("http://127.0.0.1:9")
    co._runs["r1"] = {
        "run_id": "r1", "pipeline": "p", "state": "running",
        "params": {"commodity": "gold", "_run": {"x": 1}},
        "steps": {"build": {"state": "succeeded",
                            "result": {"huge": "x" * 5000, "degraded": True,
                                       "reason": "缺序列"}},
                  "audit": {"state": "failed",
                            "error": {"code": "boom", "message": "炸了"}}},
        "warnings": [{"step": "build", "reason": "缺序列"}],
    }
    ctx = co._run_context("r1", {
        "build": {"capability": "A", "action": "build_sheet", "depends_on": []},
        "audit": {"capability": "auditor", "action": "review",
                  "depends_on": ["build"]},
    })
    assert ctx["run_id"] == "r1" and ctx["pipeline"] == "p"
    assert "_run" not in ctx["params"]          # 内部键不外泄
    build = {s["name"]: s for s in ctx["steps"]}["build"]
    assert build["degraded"] is True and build["degraded_reason"] == "缺序列"
    assert "huge" not in json.dumps(ctx, ensure_ascii=False)   # 不带结果正文
    audit = {s["name"]: s for s in ctx["steps"]}["audit"]
    assert audit["state"] == "failed" and audit["error"]["code"] == "boom"