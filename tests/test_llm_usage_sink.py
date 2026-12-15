"""LLM 统一层把 usage 发给旁路记录器（费用/调用追踪用）。"""
from multi_agent.integrations import llm


def test_chat_emits_usage_event(monkeypatch):
    events = []
    fn = lambda prompt: "答复"
    fn.last_usage = {"prompt_tokens": 11, "completion_tokens": 7, "cached_tokens": 2}
    monkeypatch.setattr(llm, "resolve", lambda p, caller=None: (fn, "http", ""))
    llm.add_usage_sink(events.append)
    try:
        out = llm.chat({"prompt": "hi", "model": "demo", "caller": "test"})
    finally:
        llm.remove_usage_sink(events.append)
    assert out["ok"] and out["usage"]["prompt_tokens"] == 11
    assert events and events[0]["model"] == "demo"
    assert events[0]["caller"] == "test"
    assert events[0]["usage"]["completion_tokens"] == 7
