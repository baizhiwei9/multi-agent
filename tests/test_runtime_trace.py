"""通用运行追踪：模型调用/费用/报告落盘；不依赖 atexit 也能测试。"""
import json

from multi_agent.observability.runtime_trace import RuntimeTrace


def test_runtime_trace_records_model_cost_and_report(tmp_path):
    t = RuntimeTrace(tmp_path, title="demo", profile=False,
                     atexit_enabled=False).start()
    t.record_model_call({
        "caller": "test", "profile": "chat", "model": "deepseek-ai/DeepSeek-R1",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 1000},
        "ok": True, "elapsed_s": 0.1, "prompt_chars": 10, "response_chars": 5,
    })
    t.record_agent_call(agent_id="a1", capability="A", action="run", duration_ms=3)
    t.finish()
    assert (tmp_path / "runtime_report.md").exists()
    assert (tmp_path / "runtime_trace.json").exists()
    assert (tmp_path / "runtime_model_calls.json").exists()
    assert (tmp_path / "runtime_cost.json").exists()
    cost = json.loads((tmp_path / "runtime_cost.json").read_text(encoding="utf-8"))
    assert cost["total"] > 0
    data = json.loads((tmp_path / "runtime_trace.json").read_text(encoding="utf-8"))
    assert data["model_calls"][0]["model"] == "deepseek-ai/DeepSeek-R1"
    assert data["agent_calls"][0]["capability"] == "A"
