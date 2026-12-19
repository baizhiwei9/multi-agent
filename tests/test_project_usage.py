"""项目级 DSH 用量统计：父类统一归属，开发/其他单独一类。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from multi_agent.observability import dsh_usage, project_usage


class _Proj:
    def __init__(self, name, presets=(), markers=()):
        self.name = name
        self.usage_presets = presets
        self.usage_markers = markers


def test_schedule_targets_ignore_creator_chat(monkeypatch, tmp_path):
    sched = tmp_path / "schedule.json"
    sched.write_text(json.dumps({
        "tables": {"tasks": {
            "t1": {
                "record": {"title": "BalanceAI 每日供需日报（飞书）",
                           "prompt": "跑 BalanceAI 日报"},
                "target": {"sessionId": "session-run"},
                "involvedSessionIds": ["session-chat"],
                "deliveryHistory": {"records": [
                    {"targetSessionId": "session-old"}]},
            },
            "t2": {
                "record": {"title": "医药管线每日扫描", "prompt": "无关"},
                "target": {"sessionId": "session-other"},
            },
        }}
    }), encoding="utf-8")
    monkeypatch.setenv("DSH_SCHEDULE_FILE", str(sched))
    assert project_usage.project_session_ids(["BalanceAI"]) == [
        "session-old", "session-run"]
    assert project_usage.project_session_ids(["BalanceAI"]) != [
        "session-chat", "session-run"]


def test_usage_by_project_separates_dev(monkeypatch):
    monkeypatch.setattr(project_usage, "schedule_targets_by_text", lambda: [
        ("BalanceAI 每日", ["session-run"]),
        ("医药管线每日", ["session-pharma"]),
    ])
    rows = [
        {"session_id": "session-run", "preset": "standard", "model": "m",
         "calls": 2, "prompt": 100, "cached": 0, "completion": 10},
        {"session_id": "session-pharma", "preset": "standard", "model": "m",
         "calls": 1, "prompt": 50, "cached": 0, "completion": 5},
        {"session_id": "session-chat", "preset": "balance-ai", "model": "m",
         "calls": 1, "prompt": 20, "cached": 0, "completion": 2},
        {"session_id": "session-dev", "preset": "standard", "model": "m",
         "calls": 3, "prompt": 30, "cached": 0, "completion": 3},
        {"session_id": "session-qq", "preset": "", "model": "m",
         "calls": 4, "prompt": 40, "cached": 0, "completion": 4},
        {"session_id": "session-creative", "preset": "creative", "model": "m",
         "calls": 1, "prompt": 10, "cached": 0, "completion": 1},
    ]
    monkeypatch.setattr(dsh_usage, "collect_sessions",
                        lambda *a, **k: {"rows": rows})

    def fake_summary(rs, **kwargs):
        rs = list(rs)
        calls = sum(int(r.get("calls") or 0) for r in rs)
        return {"events": calls, "calls": calls, "total": float(calls),
                "rows": []}

    monkeypatch.setattr(dsh_usage, "summarize_rows", fake_summary)
    projects = [
        _Proj("futures-balance", ("balance-ai",), ("BalanceAI",)),
        _Proj("pharma", (), ("医药管线",)),
        _Proj("creative", ("creative",)),
    ]
    since = datetime.now(timezone.utc) - timedelta(days=1)
    until = datetime.now(timezone.utc)
    data = project_usage.usage_by_project(projects, since, until)
    assert data["projects"]["futures-balance"]["events"] == 3
    assert data["projects"]["pharma"]["events"] == 1
    assert data["projects"]["creative"]["events"] == 1
    assert data["dev"]["events"] == 7  # dev 3 + qq 4
    assert sum(p["events"] for p in data["projects"].values()) + \
        data["dev"]["events"] == 12


def test_project_base_usage_summary(monkeypatch):
    from multi_agent.projects.base import Project

    class Demo(Project):
        name = "demo"
        usage_presets = ("demo-preset",)
        usage_markers = ()

    monkeypatch.setattr(dsh_usage, "collect_sessions", lambda *a, **k: {
        "rows": [
            {"session_id": "s1", "preset": "demo-preset", "model": "m",
             "calls": 1, "prompt": 10, "cached": 0, "completion": 2},
            {"session_id": "s2", "preset": "standard", "model": "m",
             "calls": 1, "prompt": 10, "cached": 0, "completion": 2},
        ]})
    monkeypatch.setattr(dsh_usage, "summarize_rows", lambda rs, **k: {
        "events": len(list(rs)), "calls": len(list(rs)),
        "total": float(len(list(rs))), "rows": []})
    out = Demo().usage_summary(datetime.now(timezone.utc),
                               datetime.now(timezone.utc))
    assert out["events"] == 1
    assert out["total"] == 1.0
    assert Demo().describe()["usage_presets"] == ["demo-preset"]


def test_dsh_usage_reads_provider_usage(tmp_path):
    node = dsh_usage.node_bin()
    if not node:
        pytest.skip("没有 node，跳过 DSH 会话日志解析")
    session_dir = tmp_path / "sessions" / "ws" / "s1"
    session_dir.mkdir(parents=True)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    lines = [
        {"type": "session", "agentPreset": "balance-ai"},
        {"type": "request/header", "time": now_ms,
         "data": {"header": {"config": {"provider": "deepseek-official",
                                         "model": "deepseek-flash"}}}},
        {"type": "assistant/message", "seq": 1, "time": now_ms,
         "data": {"usage": {"inputTokens": 1_000_000, "outputTokens": 0,
                            "cacheReadTokens": 0, "cacheWriteTokens": 0},
                  "message": {"id": "m1"}}},
    ]
    (session_dir / "session.v4.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    until = datetime.now(timezone.utc) + timedelta(hours=1)
    out = dsh_usage.collect_sessions(since, until, sessions=tmp_path / "sessions",
                                     node=node)
    assert not out.get("error")
    assert len(out["rows"]) == 1
    row = out["rows"][0]
    assert row["session_id"] == "s1"
    assert row["preset"] == "balance-ai"
    assert row["prompt"] == 1_000_000
    summary = dsh_usage.summarize_rows(out["rows"])
    assert summary["events"] == 1
    assert summary["total"] == pytest.approx(1.0)
