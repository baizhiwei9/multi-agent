"""autopilot 的纯函数：发言顺序、事实计数、裁决行、报告骨架。"""
from __future__ import annotations

from examples.detective_panel.run_autopilot import (_facts, _report, _role_order,
                                                    _verdict_line)

ROLES = [
    {"capability": "supervisor", "actions": ["argue", "verdict"]},
    {"capability": "bull_policy", "actions": ["argue"]},
    {"capability": "analyst_macro", "actions": ["brief"]},
    {"capability": "challenger", "actions": ["argue"]},
]


def test_role_order_puts_analysts_first_and_manager_last():
    order = _role_order(ROLES)
    assert order[0] == "analyst_macro"
    assert order[-1] == "challenger"
    assert order.index("supervisor") > order.index("bull_policy")


def test_facts_counts_only_checkable_lines():
    assert _facts("证据：MA40=135.542（2026-11-27）") == 1
    assert _facts("利差 38.78bp，分位 0.076") == 0       # 没有字段名，不算可核对
    assert _facts("结论：看多，没有数字") == 0


def test_verdict_line_prefers_explicit_prefix():
    text = "先寒暄一句\n裁决：观望，仓位 1-2 成\n证伪：跌破 MA40"
    assert _verdict_line(text).startswith("裁决：")
    assert _verdict_line("没有前缀\n第二行") == "没有前缀"


def test_report_has_verdict_and_speaker_sections():
    items = [
        {"seq": 1, "role": "analyst_macro", "text": "倾向：中性\n证据：PMI=49.8（2026-11-30）"},
        {"seq": 2, "role": "supervisor", "text": "裁决：观望\n证据：MA40=135.542（2026-11-27）"},
    ]
    md = _report("今日债市", "窗口 30 小时", items,
                 ["analyst_macro", "supervisor"])
    assert "## 结论（先看这个）" in md
    assert "裁决：观望" in md
    assert "### supervisor（#2）" in md
    assert "| supervisor | 1 | 1 |" in md