"""启动预算与省钱档：模式判定、降档/跳过路由、llm/chat 钩子、余额解析。"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from multi_agent.observability import budget
from multi_agent.integrations import llm as L

FLASH = "deepseek-ai/DeepSeek-V4.1-Flash"


def _write_day(tmp_path, prompt_tokens, completion_tokens=0, model=FLASH):
    day = datetime.now().astimezone().date().isoformat()
    rec = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model": model, "profile": "detective_deep", "caller": "test",
        "ok": True, "degraded": False,
        "usage": {"model": model, "prompt_tokens": prompt_tokens,
                  "completion_tokens": completion_tokens, "cached_tokens": 0},
    }
    path = tmp_path / f"usage-{day}.jsonl"
    path.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_budget_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MULTI_AGENT_USAGE_DIR", str(tmp_path))
    for name in ("MULTI_AGENT_BUDGET_TOKEN_LIMIT", "MULTI_AGENT_BUDGET_COST_LIMIT",
                 "MULTI_AGENT_BUDGET_MODE", "MULTI_AGENT_BUDGET_DISABLE"):
        monkeypatch.delenv(name, raising=False)
    budget.reset_cache()
    try:
        yield
    finally:
        budget.reset_cache()


def test_no_limit_is_normal_and_does_not_route(tmp_path):
    _write_day(tmp_path, 1_000_000)
    st = budget.probe()
    assert st["mode"] == "normal"
    assert st["limits_configured"] is False
    assert st["remaining"]["tokens"] is None
    assert st["used"]["tokens"] == 1_000_000
    r = budget.route("debate")
    assert r["action"] == "none" and r["profile"] == "debate"


def test_token_limit_modes(monkeypatch, tmp_path):
    _write_day(tmp_path, 800_000)

    monkeypatch.setenv("MULTI_AGENT_BUDGET_TOKEN_LIMIT", "1000000")
    st = budget.probe()
    assert st["mode"] == "economy"
    assert st["remaining"]["tokens"] == pytest.approx(200_000)

    monkeypatch.setenv("MULTI_AGENT_BUDGET_TOKEN_LIMIT", "850000")
    st = budget.probe()
    assert st["mode"] == "critical" and st["exhausted"] is False

    monkeypatch.setenv("MULTI_AGENT_BUDGET_TOKEN_LIMIT", "700000")
    st = budget.probe()
    assert st["mode"] == "critical" and st["exhausted"] is True

    monkeypatch.setenv("MULTI_AGENT_BUDGET_TOKEN_LIMIT", "2000000")
    assert budget.probe()["mode"] == "normal"


def test_cost_limit_uses_estimated_spend(monkeypatch, tmp_path):
    # Flash 输入价 1.0 元/百万 token：1M prompt tokens ≈ ¥1.0
    _write_day(tmp_path, 1_000_000)
    monkeypatch.setenv("MULTI_AGENT_BUDGET_COST_LIMIT", "3.0")
    st = budget.probe()
    assert st["used"]["cost"] == pytest.approx(1.0)
    assert st["mode"] == "normal"
    monkeypatch.setenv("MULTI_AGENT_BUDGET_COST_LIMIT", "1.3")
    st = budget.probe()
    assert st["remaining"]["cost"] == pytest.approx(0.3)
    assert st["mode"] == "economy"


def test_route_economy_downgrades(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_BUDGET_MODE", "economy")
    budget.reset_cache()
    r = budget.route("debate")
    assert r["action"] == "downgrade" and r["profile"] == "detective_deep"
    assert budget.route("planner")["profile"] == "detective_deep"
    assert budget.route("chat")["action"] == "none"
    assert budget.route("debate", {"budget_exempt": True})["action"] == "none"


def test_route_critical_skips_optional_and_downgrades(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_BUDGET_MODE", "critical")
    budget.reset_cache()
    assert budget.route("logger")["action"] == "skip"
    assert budget.route("judge")["action"] == "skip"
    r = budget.route("debate")
    assert r["action"] == "downgrade" and r["profile"] == "detective_fast"
    assert budget.route("detective_deep")["profile"] == "detective_fast"
    assert budget.route("judge_pro")["action"] == "none"


def test_llm_chat_applies_budget_route(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_BUDGET_MODE", "critical")
    budget.reset_cache()
    seen = []

    def fake_resolve(params, caller=None):
        seen.append(dict(params))
        fn = lambda prompt: "答复"
        fn.last_usage = {"prompt_tokens": 10, "completion_tokens": 5}
        return fn, "http", ""

    monkeypatch.setattr(L, "resolve", fake_resolve)
    events = []
    L.add_usage_sink(events.append)
    try:
        out = L.chat({"prompt": "hi", "profile": "debate", "caller": "t"})
        assert out["ok"]
        assert out["profile"] == "detective_fast"
        assert out["profile_requested"] == "debate"
        assert out["budget_mode"] == "critical"
        assert out["budget_action"] == "downgrade"
        assert seen and seen[0]["profile"] == "detective_fast"

        skipped = L.chat({"prompt": "hi", "profile": "logger"})
        assert skipped["ok"] is False and skipped["degraded"] is True
        assert skipped["budget_action"] == "skip"
        assert len(seen) == 1            # skip 不调用 resolve

        exempt = L.chat({"prompt": "hi", "profile": "logger", "budget_exempt": True})
        assert exempt["ok"] is True and seen[-1]["profile"] == "logger"
    finally:
        L.remove_usage_sink(events.append)
    assert events and events[0]["budget_mode"] == "critical"
    assert events[0]["profile_requested"] == "debate"


def test_disable_env_turns_routing_off(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_BUDGET_MODE", "critical")
    monkeypatch.setenv("MULTI_AGENT_BUDGET_DISABLE", "1")
    budget.reset_cache()
    assert budget.probe()["mode"] == "disabled"
    assert budget.route("debate")["action"] == "none"


def test_parse_balance_payloads():
    sf = {"code": 20000, "data": {"balance": "12.5", "totalBalance": "12.5"}}
    assert budget._parse_balance("siliconflow", sf) == (12.5, "CNY")
    ds = {"is_available": True,
          "balance_infos": [{"currency": "CNY", "total_balance": "110.00"}]}
    assert budget._parse_balance("deepseek", ds) == (110.0, "CNY")
    assert budget._parse_balance("deepseek", {}) == (None, "")
    assert budget._parse_balance("other", sf) == (None, "")


def test_probe_balance_without_configured_endpoints_is_safe(monkeypatch):
    for name in ("LLM_URL", "AUDIT_LLM_URL", "LLM_TOKEN", "AUDIT_LLM_TOKEN",
                 "DEEPSEEK_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    out = budget.probe_balance(timeout_s=0.5)
    assert out["ok"] is False
    assert out["rows"] == []


def test_describe_reports_mode_and_limits(monkeypatch, tmp_path):
    _write_day(tmp_path, 500)
    text = budget.describe(budget.probe())
    assert "预算模式：normal" in text and "未设置日预算上限" in text
    monkeypatch.setenv("MULTI_AGENT_BUDGET_TOKEN_LIMIT", "10000")
    budget.reset_cache()
    text = budget.describe(budget.probe())
    assert "剩余" in text and "今日 token 上限 10000" in text


def test_cli_budget_status_returns_ok(capsys):
    from multi_agent.cli import main

    rc = main(["budget-status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] in ("normal", "economy", "critical", "disabled")