"""情景合成器单元测试：42/30/28 复算、概率校验、敏感性、起点对比。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.frameworks.scenario import ScenarioBook  # noqa: E402

# MATT Research 2026-12-04 的那组数：情形 A 0.55 / B 0.45
REPORT = [
    {"id": "A", "label": "书面不利结论", "prob": 0.55,
     "weights": {"特有折价": 0.35, "竞争重排": 0.30, "总量冲击": 0.35}},
    {"id": "B", "label": "施压辞职", "prob": 0.45,
     "weights": {"特有折价": 0.50, "竞争重排": 0.30, "总量冲击": 0.20}},
]


def test_reproduces_report_weights():
    res = ScenarioBook(REPORT).compose()
    assert res["ok"], res["problems"]
    assert abs(res["composite"]["特有折价"] - 0.4175) < 1e-6   # 报告写 42%
    assert abs(res["composite"]["竞争重排"] - 0.30) < 1e-6
    assert abs(res["composite"]["总量冲击"] - 0.2825) < 1e-6
    assert res["dominant"] == "特有折价"


def test_probability_sum_not_one_is_reported():
    bad = [dict(REPORT[0], prob=0.7), dict(REPORT[1], prob=0.5)]
    book = ScenarioBook(bad)
    assert book.validate()
    res = book.compose()
    assert res["ok"] is False
    assert res["prob_normalized"] is True     # 概率被按比例归一，不静默当 1


def test_sensitivity_flags_pivot():
    book = ScenarioBook(REPORT)
    out = book.sensitivity(0.1)
    assert out["base_dominant"] == "特有折价"
    # 把 B 的概率往上推，特有折价仍应占优（B 下特有折价 50%）
    assert "moves" in out and len(out["moves"]) == 4


def test_compare_marks_changes():
    book = ScenarioBook(REPORT)
    res = book.compare({"特有折价": 0.45, "竞争重排": 0.25, "总量冲击": 0.30})
    assert res["rows"][0]["reading"] == "竞争重排"      # +0.05 变动最大
    spec = next(r for r in res["rows"] if r["reading"] == "特有折价")
    assert abs(spec["change"] + 0.0325) < 1e-3
    assert res["changed"]


def test_missing_weights_flagged():
    book = ScenarioBook([{"id": "A", "prob": 0.5, "weights": {}},
                         {"id": "B", "prob": 0.5, "weights": {"x": 1.0}}])
    problems = book.validate()
    assert any("没有权重" in p for p in problems)