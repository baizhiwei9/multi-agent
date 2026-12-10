#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股票专用风控官（stock_risk_manager）测试。

覆盖：档位→仓位上限、红灯否决、评分未执行不放行、非股票资产类别不适用、
文字版逐字保留、RISK_BRIEF 可被 parse_brief 解析、register_stock 只挂 stock_risk。
"""
from __future__ import annotations

import pytest

from multi_agent.integrations.risk import (
    NotApplicableError,
    StockRiskManager,
    parse_brief,
    register_stock,
    run_stock_action,
    stock_band,
)

TEXT = """全市场风控评分｜2026-11-27
总分 49.1 / 100　档位：高风险　全市场总仓位上限 20%
计分口径：已得 45.64 分 / 可评 93 分（缺失 7 分未计入）
权重分摊：缺失 7 分的权重按比例分给其余项（各项权重 ×1.0753，可评 93 → 100）；总分 = Σ(得分 × 1.0753) = 49.1

红灯检查：1 / 3 命中（一票否决，直接判高风险、仓位 ≤20%）
  · 全市场 MA60 线下占比 >70%：命中（线下 1435 / 有效 1794 只 = 79.99%）

情绪层 32 分 → 实得 17.72 / 可评 32（55.4%）
  · 融资余额环比（12 分 → 分摊后 12.90 分）得分 3.44：融资余额 21071 亿元，5 交易日环比 -1.71%"""


class _RT:
    """最小 runtime：只记录 add_handler。"""

    def __init__(self):
        self.handlers = {}

    def add_handler(self, capability, action, fn):
        self.handlers[(capability, action)] = fn


@pytest.mark.parametrize("score,grade,cap,action", [
    (88, "低风险", 80, "full_open"),
    (75, "低风险", 80, "full_open"),
    (74.9, "中低风险", 60, "open"),
    (60, "中低风险", 60, "open"),
    (59.9, "中性", 40, "reduce_30"),
    (45, "中性", 40, "reduce_30"),
    (44.9, "高风险", 20, "flat_only"),
    (0, "高风险", 20, "flat_only"),
])
def test_stock_band(score, grade, cap, action):
    b = stock_band(score)
    assert (b["grade"], b["cap"], b["action"]) == (grade, cap, action)


def test_stock_band_missing_score():
    b = stock_band(None)
    assert b["cap"] == 0 and b["action"] == "flat_only" and b["grade"] is None


def test_red_flag_vetoes_and_caps():
    out = run_stock_action("brief", {"data": {"asset_class": "equity", "risk_text": TEXT,
                                              "risk_score": {"score": 62.0, "grade": "中低风险",
                                                             "position_cap": 60,
                                                             "red_flag_hit": True}}})
    assert out["ok"] is True
    assert out["veto"] is True
    assert out["action"] == "flat_only"
    # 红灯把上限压到 20，即使档位本身给 60
    assert out["position_cap"] == 20


def test_red_flag_parsed_from_text_when_fields_absent():
    out = run_stock_action("brief", {"data": {"asset_class": "equity", "risk_text": TEXT}})
    assert out["ok"] is True
    assert out["veto"] is True              # 文字版里“1 / 3 命中” → 红灯
    assert out["risk_score"] == 49
    assert out["position_cap"] == 20


def test_not_run_blocks_instead_of_defaulting_full():
    out = run_stock_action("brief", {"data": {"asset_class": "equity", "risk_text": ""}})
    assert out["ok"] is True
    assert out["veto"] is True
    assert out["action"] == "flat_only"
    assert out["position_cap"] == 0

    fields = StockRiskManager().analyze({"asset_class": "equity", "risk_text": ""})
    assert "未执行" in fields["summary"]["reason"]
    assert fields["position_constraints"]["max_position_pct"] == 0


def test_non_equity_not_applicable():
    out = run_stock_action("brief", {"data": {"asset_class": "futures", "risk_text": TEXT}})
    assert out["ok"] is False and out["not_applicable"] is True
    assert out["use_role"] == "risk_manager"
    with pytest.raises(NotApplicableError):
        StockRiskManager().generate_report({"asset_class": "bond", "risk_text": TEXT})


def test_text_is_preserved_verbatim():
    brief = StockRiskManager().generate_report({"asset_class": "equity", "risk_text": TEXT})
    for line in TEXT.splitlines():
        assert line in brief
    assert "[MARKET_RISK_SCORE]" in brief
    assert "sender: stock_risk_manager" in brief


def test_brief_is_parseable():
    brief = StockRiskManager().generate_report(
        {"asset_class": "equity", "risk_text": TEXT,
         "risk_score": {"score": 49.1, "red_flag_hit": False, "missing": ["below_book"]}})
    parsed = parse_brief(brief)
    assert parsed["asset_class"] == "equity"
    assert parsed["summary"]["risk_score"] == 49
    assert parsed["summary"]["action"] == "reduce_30"
    assert parsed["veto"]["triggered"] is False


def test_register_stock_only_adds_capability():
    rt = _RT()
    register_stock(rt)
    assert ("stock_risk", "brief") in rt.handlers
    assert ("risk", "brief") not in rt.handlers
    out = rt.handlers[("stock_risk", "brief")]({"data": {"asset_class": "equity",
                                                          "risk_text": TEXT}}, {})
    assert out["ok"] is True

def test_data_action_result_flat_shape_is_accepted():
    """data/market_risk 的结果是平铺字段（score/text 在顶层），风控官要直接吃得下。"""
    result = {"ok": True, "source": "data_hub.stocks.risk", "as_of": "2026-11-27",
              "score": 49.1, "grade": "高风险", "position_cap": 20,
              "red_flag_hit": True, "red_flags": [], "missing": [], "text": TEXT}
    out = run_stock_action("brief", {"data": result, "asset_class": "equity"})
    assert out["ok"] and out["risk_score"] == 49   # 回执按整数分（parse_brief 口径）
    assert out["veto"] is True and out["position_cap"] == 20
    assert "[MARKET_RISK_SCORE]" in out["brief"] and "总分 49.1 / 100" in out["brief"]


def test_failed_fetch_is_treated_as_not_run():
    """取数失败（ok:false）→ 没有文字版和分数 → 按未执行否决，仓位 0。"""
    out = run_stock_action("brief", {"data": {"ok": False, "error": "DataHub 路径不存在"},
                                     "asset_class": "equity"})
    assert out["ok"] and out["veto"] is True and out["position_cap"] == 0
    assert "未执行" in out["brief"]


def test_missing_payload_self_fetches_official_action(monkeypatch):
    """流水线只给空 risk_text/risk_score 时，风控官自己调 data/market_risk 取数。"""
    from multi_agent.integrations import data_feed as D

    called = {}

    def fake(params):
        called.update(params)
        return {"ok": True, "source": "data_hub.stocks.risk", "as_of": "2026-11-27",
                "score": 49.1, "grade": "高风险", "position_cap": 20,
                "red_flag_hit": False, "missing": [], "text": TEXT}

    monkeypatch.setattr(D, "market_risk", fake)
    out = run_stock_action("brief", {"data": {"asset_class": "equity",
                                              "risk_text": "", "risk_score": {}},
                                     "as_of": "2026-11-27", "datahub_path": "/tmp/hub"})
    assert called["datahub_path"] == "/tmp/hub" and called["as_of"] == "2026-11-27"
    assert out["ok"] and out["risk_score"] == 49
    assert out["veto"] is False and out["action"] == "reduce_30"


def test_self_fetch_failure_is_not_run(monkeypatch):
    """取数失败不让整步抛错：按 not_run 明确否决，仓位 0。"""
    from multi_agent.integrations import data_feed as D

    monkeypatch.setattr(D, "market_risk",
                        lambda p: {"ok": False, "error": "DataHub 路径不存在"})
    out = run_stock_action("brief", {"data": {"asset_class": "equity",
                                              "risk_text": "", "risk_score": {}}})
    assert out["ok"] and out["veto"] is True and out["position_cap"] == 0
