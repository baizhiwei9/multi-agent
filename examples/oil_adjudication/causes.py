"""油价下跌的原因树：每条都必须可证伪、可复现。

阈值是示例口径，按你的库与品种改；改完结论可能变，这没关系——裁决要的
是"可复现地改"，而不是"永远给出同一个故事"。
"""
from __future__ import annotations

from typing import Any, Dict, List

CLAIM = {"statement": "2026-12-11 油价下跌的主因是库存超预期累库"}


def causes() -> List[Dict[str, Any]]:
    return [
        {
            "id": "inventory",
            "statement": "美国商业原油库存超预期累库",
            "weight": 3.0,
            "expect": [{"key": "inv_change_mmbbl", "op": "gt", "value": 3.0}],
            "refute": [{"key": "inv_change_mmbbl", "op": "lt", "value": -2.0}],
            "reproducibility": {"source": "EIA WPSR", "window": "截至 2026-12-05 当周",
                                "entry": "EIA v2 /petroleum/stoc/wstk WCESTUS1"},
            "check": {"capability": "data", "action": "fetch_wpsr",
                      "params": {"series": "WCESTUS1"}},
        },
        {
            "id": "demand",
            "statement": "炼厂开工下降，需求端走弱",
            "weight": 2.5,
            "expect": [{"key": "util_change_pct", "op": "lt", "value": -1.0}],
            "refute": [{"key": "util_change_pct", "op": "gt", "value": 1.0}],
            "reproducibility": {"source": "EIA WPSR", "window": "截至 2026-12-05 当周",
                                "entry": "EIA v2 refinery utilization"},
            "check": {"capability": "data", "action": "fetch_wpsr",
                      "params": {"field": "refinery_util_pct"}},
        },
        {
            "id": "usd",
            "statement": "美元走强压制以美元计价的原油",
            "weight": 1.5,
            "expect": [{"key": "dxy_change_pct", "op": "gt", "value": 0.5}],
            "refute": [{"key": "dxy_change_pct", "op": "lt", "value": -0.5}],
            "reproducibility": {"source": "美元指数日线", "window": "2026-12-11 当日",
                                "entry": "DXY 收盘 / 前收"},
            "check": {"capability": "data", "action": "fetch_quote",
                      "params": {"symbol": "DXY"}},
        },
        {
            "id": "geopolitics",
            "statement": "地缘风险溢价回吐",
            "weight": 1.5,
            "expect": [{"key": "ovx_change_pct", "op": "lt", "value": -5.0}],
            "refute": [{"key": "ovx_change_pct", "op": "gt", "value": 5.0}],
            "reproducibility": {"source": "原油期权隐含波动（OVX 代理）",
                                "window": "2026-12-11 当日", "entry": "OVX 收盘 / 前收"},
            "check": {"capability": "data", "action": "fetch_quote",
                      "params": {"symbol": "OVX"}},
        },
        {
            "id": "supply",
            "statement": "OPEC+ 增产导致供给宽松",
            "weight": 2.0,
            "expect": [{"key": "opec_supply_change_mmbd", "op": "gt", "value": 0.3}],
            "refute": [{"key": "opec_supply_change_mmbd", "op": "lt", "value": -0.3}],
            "reproducibility": {"source": "OPEC MOMR / 二手来源", "window": "2026-12 月报",
                                "entry": "待接入"},
            "check": {"capability": "data", "action": "fetch_opec",
                      "params": {"report": "MOMR"}},
        },
    ]