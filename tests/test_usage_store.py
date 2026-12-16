"""跨进程每日用量账本。"""
from __future__ import annotations

import json

from multi_agent.integrations import llm
from multi_agent.observability import usage_store


def _event(day: str, prompt: int = 1_000_000, model: str = "deepseek-ai/DeepSeek-V4.1-Flash"):
    return {"model": model, "caller": "test", "profile": "chat",
            "ok": True, "usage": {"prompt_tokens": prompt,
                                  "completion_tokens": 0, "cached_tokens": 0}}


def test_daily_summary_filters_by_day(monkeypatch, tmp_path):
    monkeypatch.delenv("MULTI_AGENT_USAGE_DISABLE", raising=False)
    usage_store.record(_event("2026-12-16T10:00:00+08:00"),
                       root=tmp_path, when="2026-12-16T10:00:00+08:00")
    usage_store.record(_event("2026-12-17T10:00:00+08:00", prompt=500_000),
                       root=tmp_path, when="2026-12-17T10:00:00+08:00")

    from datetime import date
    a = usage_store.daily_summary(date(2026, 12, 16), root=tmp_path)
    b = usage_store.daily_summary(date(2026, 12, 17), root=tmp_path)
    assert a["events"] == 1 and a["metered"] == 1
    assert b["events"] == 1 and b["metered"] == 1
    assert a["total"] > b["total"] > 0


def test_unmetered_and_unpriced_are_visible(monkeypatch, tmp_path):
    monkeypatch.delenv("MULTI_AGENT_USAGE_DISABLE", raising=False)
    usage_store.record(_event("2026-12-16T10:00:00+08:00", model="no-such-model"),
                       root=tmp_path, when="2026-12-16T10:00:00+08:00")
    usage_store.record({"model": "m", "caller": "test", "ok": False, "usage": {}},
                       root=tmp_path, when="2026-12-16T11:00:00+08:00")
    from datetime import date
    s = usage_store.daily_summary(date(2026, 12, 16), root=tmp_path)
    assert s["events"] == 2 and s["metered"] == 1 and s["unmetered"] == 1
    assert s["failed"] == 1
    assert "no-such-model" in (s.get("missing") or [])
    md = "\n".join(usage_store.format_markdown(s))
    assert "未定价" in md and "失败调用" in md


def test_llm_chat_auto_records(monkeypatch, tmp_path):
    monkeypatch.delenv("MULTI_AGENT_USAGE_DISABLE", raising=False)
    monkeypatch.setenv("MULTI_AGENT_USAGE_DIR", str(tmp_path))
    fn = lambda prompt: "答复"
    fn.last_usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0,
                     "cached_tokens": 0}
    monkeypatch.setattr(llm, "resolve", lambda p, caller=None: (fn, "http", ""))
    out = llm.chat({"prompt": "hi", "model": "deepseek-ai/DeepSeek-V4.1-Flash",
                    "caller": "test-caller"})
    assert out["ok"]
    from datetime import datetime
    s = usage_store.daily_summary(datetime.now().astimezone().date(), root=tmp_path)
    assert s["events"] == 1
    assert s["rows"][0]["callers"] == ["test-caller"]
    assert s["total"] == 1.0


def test_cli_record(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("MULTI_AGENT_USAGE_DISABLE", raising=False)
    code = usage_store.main([
        "record", "--model", "deepseek-ai/DeepSeek-V4.1-Flash",
        "--caller", "news-search", "--prompt-tokens", "1000000",
        "--completion-tokens", "0", "--ts", "2026-12-16T10:00:00+08:00",
        "--root", str(tmp_path)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] and payload["path"].endswith("usage-2026-12-16.jsonl")
