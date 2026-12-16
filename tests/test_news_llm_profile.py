"""新闻 triage 默认走 fast 档，别误用通用 chat 档烧贵模型。"""
from __future__ import annotations

from multi_agent.frameworks import keywords


def test_judge_via_llm_uses_fast_profile(monkeypatch):
    seen = {}

    def fake_chat(params):
        seen.update(params)
        return {"degraded": False, "text": "YES"}

    monkeypatch.setattr("multi_agent.integrations.llm.chat", fake_chat)
    got = keywords.judge_via_llm("筛选新闻")({"group": "g", "line": "铜矿停产"})
    assert got is True
    assert seen["profile"] == "detective_fast"
