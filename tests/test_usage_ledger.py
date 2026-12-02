# -*- coding: utf-8 -*-
"""成本记账口径测试（issue #90）。

价格表全部显式传入，不读真实 `config/llm.json`——断言只取决于本文件里的数字，
换价格也不会让测试变红或变假绿。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from multi_agent.integrations.debate import _add_usage_by_model  # noqa: E402
from multi_agent.observability import cost as cost_mod  # noqa: E402
from multi_agent.observability.cost import UsageLedger, cost_of, provider_of  # noqa: E402

TABLE = {
    "flash": {"input": 1.0, "cached_input": 0.02, "output": 4.0},
    "pro": {"input": 12.0, "cached_input": 1.0, "output": 24.0},
    "siliconflow:pro": {"input": 12.0, "cached_input": 1.0, "output": 24.0},
    "deepseek:pro": {"input": 4.5, "cached_input": 0.15, "output": 13.5},
}


def test_cost_matches_hand_calculation():
    # 1,000,000 prompt（其中 200,000 命中缓存）+ 1,000,000 completion，按 pro 价
    amount, priced = cost_of("pro", 1_000_000, 200_000, 1_000_000, TABLE)
    assert priced
    expect = (800_000 * 12 + 200_000 * 1 + 1_000_000 * 24) / 1_000_000
    assert round(amount, 6) == round(expect, 6)


def test_cached_larger_than_prompt_is_trimmed():
    a, _ = cost_of("pro", 100, 10_000, 0, TABLE)
    b, _ = cost_of("pro", 100, 100, 0, TABLE)
    assert a == b      # 剪到 prompt，不会算出负的未命中量


def test_unpriced_model_is_zero_and_flagged():
    amount, priced = cost_of("no-such-model", 1_000_000, 0, 0, TABLE)
    assert amount == 0.0
    assert priced is False


def test_provider_key_wins_over_bare_model():
    bare, _ = cost_of("pro", 1_000_000, 0, 0, TABLE)
    silicon, _ = cost_of("pro", 1_000_000, 0, 0, TABLE, provider="siliconflow")
    deepseek, _ = cost_of("pro", 1_000_000, 0, 0, TABLE, provider="deepseek")
    assert silicon == bare == 12.0
    assert round(deepseek, 6) == 4.5
    # provider 认不出时退回裸 model，不因为找不到前缀就记 0
    assert cost_of("pro", 1_000_000, 0, 0, TABLE, provider="unknown")[0] == 12.0


def test_empty_usage_creates_no_row():
    led = UsageLedger()
    led.add("空调用", {})
    led.add("零值", {"prompt_tokens": 0, "completion_tokens": 0})
    assert led.rows == {}
    assert led.calls == 0


def test_merge_accumulates_rows_and_calls():
    a, b = UsageLedger(), UsageLedger()
    a.add("经理", {"prompt_tokens": 100, "completion_tokens": 10})
    b.add("质询", {"prompt_tokens": 50, "completion_tokens": 5})
    b.add("质询", {"prompt_tokens": 30, "completion_tokens": 3})
    a.merge(b)
    row = a.rows["未知模型"]
    assert row["prompt"] == 180 and row["completion"] == 18
    assert a.calls == 3


def test_summary_total_equals_sum_of_rows():
    led = UsageLedger()
    led.add("经理", {"model": "flash", "prompt_tokens": 1_000_000, "completion_tokens": 0})
    led.add("质询", {"model": "pro", "prompt_tokens": 1_000_000, "completion_tokens": 0})
    s = led.summary(TABLE)
    assert s["total"] == sum(r["cost"] for r in s["rows"])
    assert round(s["total"], 6) == 13.0        # flash 1 + pro 12
    assert s["missing"] == []
    assert "endpoint" in s
    assert s["calls"] == 2


def test_usage_by_model_buckets_by_model_field():
    buckets = {}
    _add_usage_by_model(buckets, {"usage": {"model": "flash", "prompt_tokens": 10,
                                            "completion_tokens": 1, "cached_tokens": 0}})
    _add_usage_by_model(buckets, {"usage": {"prompt_tokens": 5}, "model": "pro"})
    _add_usage_by_model(buckets, {"usage": {"prompt_tokens": 5}, "model": "pro"})
    assert buckets["flash"]["prompt_tokens"] == 10
    assert buckets["pro"]["prompt_tokens"] == 10
    assert buckets["pro"]["completion_tokens"] == 0


def test_provider_of_maps_known_hosts():
    assert provider_of("api.siliconflow.cn") == "siliconflow"
    assert provider_of("api.deepseek.com") == "deepseek"
    assert provider_of("llm.internal.example") == ""
    assert provider_of("") == ""


def test_summary_prices_by_endpoint_provider():
    """同一模型名两家单价不同：端点换家，成本表必须跟着换价，而不是永远按裸键记。"""
    table = {
        "deepseek-ai/DeepSeek-V4-Pro": {"input": 12.0, "cached_input": 1.0, "output": 24.0},
        "siliconflow:deepseek-ai/DeepSeek-V4-Pro": {"input": 12.0, "cached_input": 1.0,
                                                    "output": 24.0},
        "deepseek:deepseek-ai/DeepSeek-V4-Pro": {"input": 4.5, "cached_input": 0.15,
                                                 "output": 13.5},
    }
    led = UsageLedger()
    led.add("辩论", {"prompt_tokens": 1_000_000, "completion_tokens": 0},
            model="deepseek-ai/DeepSeek-V4-Pro")
    original = cost_mod.endpoint_host
    try:
        cost_mod.endpoint_host = lambda: "api.deepseek.com"
        official = led.summary(table)
        cost_mod.endpoint_host = lambda: "api.siliconflow.cn"
        silicon = led.summary(table)
        cost_mod.endpoint_host = lambda: "llm.internal.example"
        unknown = led.summary(table)
    finally:
        cost_mod.endpoint_host = original

    assert official["provider"] == "deepseek"
    assert round(official["total"], 6) == 4.5
    assert silicon["provider"] == "siliconflow"
    assert round(silicon["total"], 6) == 12.0
    # 认不出的端点退回裸模型名，不因为查不到前缀就记 0
    assert unknown["provider"] == ""
    assert round(unknown["total"], 6) == 12.0


def test_provider_of_model_reads_each_profiles_url(monkeypatch):
    """混用端点：按模型反查它所在的 profile 端点，不拿 chat 档一刀切。"""
    from multi_agent.integrations import llm as llm_layer

    profiles = {
        "chat": {"model": "flash", "url": "https://api.siliconflow.cn/v1"},
        "debate": {"model": "pro", "url": "https://api.deepseek.com/v1"},
        "judge": {"model": "other", "url": ""},
    }
    monkeypatch.setattr(llm_layer, "load_config", lambda *a, **k: {"profiles": profiles})
    monkeypatch.setattr(llm_layer, "profile_config",
                        lambda name="chat": profiles.get(name) or {"model": "", "url": ""})

    assert cost_mod.provider_of_model("pro") == "deepseek"
    assert cost_mod.provider_of_model("flash") == "siliconflow"
    assert cost_mod.provider_of_model("other") == ""      # 端点空：不猜
    assert cost_mod.provider_of_model("没配过") == ""


def test_summary_prices_each_row_by_its_own_endpoint(monkeypatch):
    """两行跑在两家：各按自家单价记，合计等于逐行相加；providers 列出两家。"""
    table = {
        "pro": {"input": 12.0, "cached_input": 1.0, "output": 24.0},
        "flash": {"input": 12.0, "cached_input": 1.0, "output": 24.0},
        "deepseek:pro": {"input": 4.5, "cached_input": 0.15, "output": 13.5},
    }
    led = UsageLedger()
    led.add("辩论", {"prompt_tokens": 1_000_000, "completion_tokens": 0}, model="pro")
    led.add("经理汇总", {"prompt_tokens": 1_000_000, "completion_tokens": 0}, model="flash")
    monkeypatch.setattr(cost_mod, "endpoint_host", lambda: "api.siliconflow.cn")
    monkeypatch.setattr(cost_mod, "provider_of_model",
                        lambda m: "deepseek" if m == "pro" else "")

    out = led.summary(table)
    by_model = {r["model"]: r for r in out["rows"]}
    assert by_model["pro"]["provider"] == "deepseek"
    assert round(by_model["pro"]["cost"], 6) == 4.5          # 官方价
    assert by_model["flash"]["provider"] == "siliconflow"     # 没有行级映射就用全局端点
    assert round(by_model["flash"]["cost"], 6) == 12.0
    assert round(out["total"], 6) == 16.5
    assert out["providers"] == ["deepseek", "siliconflow"]


def test_providers_lists_only_providers_actually_used(monkeypatch):
    """只跑了官方那一档时，别因为 chat 档端点也去把「混用」标出来。"""
    table = {
        "pro": {"input": 12.0, "cached_input": 1.0, "output": 24.0},
        "deepseek:pro": {"input": 4.5, "cached_input": 0.15, "output": 13.5},
    }
    led = UsageLedger()
    led.add("辩论", {"prompt_tokens": 1_000_000, "completion_tokens": 0}, model="pro")
    monkeypatch.setattr(cost_mod, "endpoint_host", lambda: "api.siliconflow.cn")
    monkeypatch.setattr(cost_mod, "provider_of_model", lambda m: "deepseek")

    out = led.summary(table)
    assert out["providers"] == ["deepseek"]
    assert out["provider"] == "siliconflow"       # 全局端点信息仍保留，二者不混
    assert round(out["total"], 6) == 4.5
