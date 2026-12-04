"""报告里补上两个工具席的节（issue #106）：验证清单不再丢、事件研究/情景合成各占一节。

盯的是四条底线，而不是排版好不好看：

1. `_build()` 必须转发 `verifications`——否则 `sections()` 里写了也永远拿不到
   （run_once 路径下这一节一直没渲染，就是这个原因）；
2. 跳过 / 降级时**一个数字都不出**，只写清缺什么，不许拿今天顶替事件日；
3. `pctile=None` 是「历史样本 < 5」，写成「—」，绝不补成 0；
4. 没传结果就整节省略，报告不该凭空多出空壳段。
"""
from __future__ import annotations

import datetime as dt

from examples.detective_panel import project as P

#: MATT 报告那组数：A 0.55 / B 0.45，两情形下「特有折价」权重 0.35 / 0.50
MATT = [
    {"id": "A", "label": "书面不利结论", "prob": 0.55,
     "weights": {"特有折价": 0.35, "竞争重排": 0.30, "总量冲击": 0.35}},
    {"id": "B", "label": "施压辞职", "prob": 0.45,
     "weights": {"特有折价": 0.50, "竞争重排": 0.30, "总量冲击": 0.20}},
]


def _prices(days: int = 40) -> dict:
    """两条价格序列：AAA 每天 +1，BBB 每天 +0.5 —— 超额方向是可算的。"""
    start = dt.date(2026, 10, 1)
    aaa, bbb = [], []
    for i in range(days):
        day = (start + dt.timedelta(days=i)).isoformat()
        aaa.append({"date": day, "close": 100.0 + i})
        bbb.append({"date": day, "close": 100.0 + i * 0.5})
    return {"AAA": aaa, "BBB": bbb}


def _build(**extra) -> str:
    """按 run_once 的形状喂 `_build()`，返回 Markdown。"""
    payload = {"topic": "测试",
               "panel": {"decision": "MODIFY", "rounds": 1, "transcript": [],
                         "judge": {}},
               "evidence": {}}
    payload.update(extra)
    return P.DetectivePanelProject()._build(payload, {})["markdown"]


# ── 1. 验证清单：这一节的存在本身就是回归点
def test_verifications_reach_report() -> None:
    md = _build(verifications={"verifications": [
        {"date": "2026-12-10", "event": "CPI", "metric": "同比",
         "threshold": ">3%", "kind": "fact", "from_which_claim": "通胀压力"},
        {"date": "2026-12-18", "event": "议息", "metric": "点阵图",
         "threshold": "降息次数", "kind": "window"},
    ]})
    assert "验证清单（何时看什么才算对错）" in md
    assert "CPI" in md and ">3%" in md
    assert "议息" in md


def test_verifications_empty_is_not_rendered() -> None:
    md = _build(verifications={})
    assert "验证清单（何时看什么才算对错）" not in md


# ── 2. 事件研究
def test_event_study_section_renders_table() -> None:
    panel = P.DetectivePanelProject()
    study = panel._event_study({"prices": _prices(), "event_day": "2026-10-10",
                                "baskets": {"AAA 篮子": ["AAA"],
                                            "BBB 篮子": ["BBB"]}}, {})
    assert study.get("ok") is True
    md = _build(event_study=study)
    assert "事件研究（分篮子超额）" in md
    assert "AAA 篮子" in md and "BBB 篮子" in md
    for win in study.get("windows") or []:
        assert "%s 收益" % win["id"] in md
        assert "%s 超额" % win["id"] in md
    assert "%" in md


def test_event_study_degraded_shows_reason_and_no_numbers() -> None:
    """缺价格 → degraded：只写缺什么，不出任何百分比。"""
    panel = P.DetectivePanelProject()
    study = panel._event_study({"event_day": "2026-10-10",
                                "baskets": {"AAA 篮子": ["AAA"]}}, {})
    assert study.get("degraded") is True
    title, lines = P.render_event_study(study)
    body = "\n".join(lines)
    assert title == "事件研究（分篮子超额）"
    assert "未产出" in body
    assert "%" not in body


def test_event_study_skipped_is_one_line() -> None:
    title, lines = P.render_event_study(
        {"skipped": True, "reason": "未给 --prices，事件研究不跑"})
    assert title == "事件研究（分篮子超额）"
    assert len(lines) == 1
    assert "未运行" in lines[0]


def test_event_study_pctile_none_is_dash() -> None:
    """`pctile=None` 只说明历史样本 < 5，不能补成 0%（那会读成「史上最弱」）。"""
    raw = {"ok": True, "event_day": "2026-01-05",
           "windows": [{"id": "t0"}], "benchmark": {"symbol": "IDX"},
           "baskets": [{"name": "甲", "returns": {"t0": 0.012},
                        "excess": {"t0": 0.004}, "pctile": {"t0": None},
                        "missing": []}],
           "meta": {"note": "收益以事件前一日收盘为基准"}}
    title, lines = P.render_event_study(raw)
    body = "\n".join(lines)
    assert "+1.20%" in body and "+0.40%" in body
    assert "—（历史样本 < 5，不给分位）" in body
    assert "- 口径：收益以事件前一日收盘为基准" in body


def test_event_study_truncates_baskets() -> None:
    raw = {"ok": True, "event_day": "2026-01-05",
           "windows": [{"id": "t0"}], "benchmark": {"symbol": "IDX"},
           "baskets": [{"name": "B%d" % i, "returns": {"t0": 0.01},
                        "excess": {"t0": 0.005}, "pctile": {"t0": 0.4},
                        "missing": []} for i in range(12)],
           "meta": {}}
    title, lines = P.render_event_study(raw)
    body = "\n".join(lines)
    assert "下表只列前 8 个" in body
    assert "B0" in body and "B7" in body
    assert "B8" not in body


# ── 3. 情景合成
def test_scenario_section_renders_weights() -> None:
    panel = P.DetectivePanelProject()
    scen = panel._scenario({"scenarios": MATT}, {})
    assert scen.get("degraded") is False
    md = _build(scenario=scen)
    assert "情景合成（概率 × 权重）" in md
    assert "主导读法：**特有折价**" in md
    assert "| 读法 | 合成权重 |" in md
    assert "敏感性：" in md and "不翻转" in md


def test_scenario_degraded_shows_problems_not_table() -> None:
    """概率不合计 100% → degraded：只摆问题，不摆合成权重表。"""
    panel = P.DetectivePanelProject()
    bad = panel._scenario({"scenarios": [
        {"id": "A", "label": "只有一个情形", "prob": 0.9,
         "weights": {"读法甲": 0.5, "读法乙": 0.5}}]}, {})
    assert bad.get("degraded") is True
    title, lines = P.render_scenario(bad)
    body = "\n".join(lines)
    assert title == "情景合成（概率 × 权重）"
    assert "未产出" in body
    assert "| 读法 | 合成权重 |" not in body


def test_scenario_skipped_is_one_line() -> None:
    title, lines = P.render_scenario(
        {"skipped": True, "reason": "未给 --scenarios，情景合成不跑"})
    assert len(lines) == 1 and "未运行" in lines[0]


# ── 4. 没传就不出节
def test_absent_payloads_render_no_sections() -> None:
    md = _build()
    assert "事件研究（分篮子超额）" not in md
    assert "情景合成（概率 × 权重）" not in md


def test_sections_order_before_verdict() -> None:
    """两节必须排在裁决之前：结论在前、理由在后是本末倒置。"""
    panel = P.DetectivePanelProject()
    md = _build(event_study=panel._event_study(
        {"prices": _prices(), "event_day": "2026-10-10",
         "baskets": {"AAA 篮子": ["AAA"]}}, {}),
        scenario=panel._scenario({"scenarios": MATT}, {}))
    assert md.index("事件研究（分篮子超额）") < md.index("## 裁决")
    assert md.index("情景合成（概率 × 权重）") < md.index("## 裁决")