"""债券交易员：均线口径、风控闸门、提示词边界与报告结构。"""
from __future__ import annotations

import json

import pytest

from examples.detective_panel import bond as B


def _series(prices):
    return [(f"2026-01-{i:02d}" if i <= 28 else f"2026-02-{i-28:02d}", float(p))
            for i, p in enumerate(prices, 1)]


def test_ma_state_normal_uptrend():
    rows = _series([100 + i * 0.1 for i in range(200)])
    st = B.ma_state(rows)
    assert st["ma_fast"] > st["ma_slow"]
    assert st["ma_slow_up"] is True
    assert st["position_pct"] > 95


def test_ma_state_detects_death_cross():
    prices = [100 + i * 0.1 for i in range(160)] + [116 - i * 0.6 for i in range(40)]
    st = B.ma_state(_series(prices))
    assert st["ma_fast"] < st["ma_slow"]
    assert st["cross"] == "death" and st["cross_date"]


def test_risk_gate_three_branches():
    base = {"ma_fast": 100.5, "ma_slow": 100.0, "ma_slow_up": True, "cross": "none"}
    cfg = B.load_config()
    assert B.risk_gate(dict(base), cfg)["gate"] == "正常"

    slow_down = dict(base, ma_slow_up=False)
    g = B.risk_gate(slow_down, cfg)
    assert g["gate"] == "减仓" and g["reasons"] == ["MA160 拐头向下"]

    death = dict(base, ma_fast=99.0, cross="death")
    assert B.risk_gate(death, cfg)["gate"] == "清仓"

    both = dict(base, ma_fast=99.0, cross="death", ma_slow_up=False)
    g2 = B.risk_gate(both, cfg)
    assert g2["gate"] == "清仓" and len(g2["reasons"]) == 2


def test_technical_prompt_only_uses_mas():
    st = {"symbol": "sh511260", "date": "2026-11-27", "close": 135.67, "fast": 40, "slow": 160,
          "ma_fast": 135.542, "ma_slow": 135.426, "spread_pct": 0.09,
          "price_vs_fast_pct": 0.09, "price_vs_slow_pct": 0.18, "cross": "none",
          "cross_date": "", "cross_days": None, "ma_slow_up": True, "ma_fast_up": True,
          "low": 134.51, "high": 136.14, "position_pct": 71, "ret20_pct": 0.25,
          "ret60_pct": 0.05}
    prompt = B.technical_prompt(st, [])
    assert "MA40 = 135.542" in prompt and "MA160 = 135.426" in prompt
    assert "不看 MACD/RSI/成交量/布林带" in prompt
    assert "立场：多 / 空 / 观望" in prompt


def test_report_has_risk_gate_and_ma():
    st = {"symbol": "sh511260", "date": "2026-11-27", "close": 135.67, "fast": 40, "slow": 160,
          "ma_fast": 135.542, "ma_slow": 135.426, "spread_pct": 0.09,
          "price_vs_fast_pct": 0.09, "price_vs_slow_pct": 0.18, "cross": "none",
          "cross_date": "", "cross_days": None, "ma_slow_up": True, "ma_fast_up": True,
          "low": 134.51, "high": 136.14, "position_pct": 71, "ret20_pct": 0.25,
          "ret60_pct": 0.05}
    gate = B.risk_gate(st)
    views = [{"speaker": "债券·宏观交易员", "text": "立场：多", "stance": "BULL"},
             {"speaker": "债券·技术交易员", "text": "立场：观望", "stance": "NEUTRAL"}]
    mgr = {"speaker": "经理", "text": "方向：多", "stance": "BULL"}
    risk = {"text": "风控结论：正常"}
    md = B.build_bond_report if hasattr(B, "build_bond_report") else None
    from examples.detective_panel.bond_agent import build_report
    out = build_report("债券到顶还是底", st, gate, views, mgr, risk,
                       {"scanned": 3, "kept": [], "dropped": 3}, True)
    assert "风控闸门：正常" in out and "MA40" in out and "结论不作数" in out

def test_yield_block_formats_and_flags_gap():
    """收益率块：值/日期/来源/分位/利差都要出来；取不到时明说，不许编。"""
    y = {"values": {"cn10y": {"value": 1.5972, "date": "2026-11-26",
                              "source": "datahub:RATE.CN.10Y"},
                    "us10y": {"value": 4.85, "date": "2026-11-25",
                              "source": "datahub:RATE.US.10Y"}},
         "percentile": {"cn10y": 2, "us10y": 93},
         "spread": {"value": 3.2528, "date": "2026-11-26"}}
    text = B._yield_block(y)
    assert "1.5972" in text and "4.8500" in text
    assert "分位 2%" in text and "分位 93%" in text
    assert "3.25" in text
    assert "没取到" in B._yield_block({"values": {}})


def test_fetch_yields_never_raises(monkeypatch):
    """三条腿全挂时返回 ok=False + missing，不抛异常、不编数字。"""
    monkeypatch.setattr(B, "_edb_series", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no edb")))
    monkeypatch.setattr(B, "_fred_series", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no fred")))
    monkeypatch.setattr(B, "_ak_cn_curve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no ak")))
    out = B.fetch_yields()
    assert out["ok"] is False and out["values"] == {} and out["missing"]
