"""报告里补上两个工具席的节（issue #106）：验证清单不再丢，两节按三态口径出数。

盯四条底线，不看排版：

1. `_build()` 必须转发 `verifications` —— `sections()` 里早写好了「验证清单」的渲染，
   `run_once` 也一直在传，唯独 `_build()` 的白名单不放行，所以这一节在 run_once
   路径下从来没渲染过（issue 里那个「真 bug」）；
2. 事件研究每格给「收益/超额」两个数：只看超额会丢掉「涨了多少」这个前提；
3. `pctile=None` 是「历史同类事件样本 < 5」，写「—」并注明，绝不补成 0；
4. 跳过 / 降级时**一个数字都不出**，只写清缺什么。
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


def _study() -> dict:
    return P.DetectivePanelProject()._event_study(
        {"prices": _prices(), "event_day": "2026-10-10",
         "baskets": {"AAA 篮子": ["AAA"], "BBB 篮子": ["BBB"]}}, {})


# ── 1. 验证清单：这一节能出现本身就是回归点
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


# ── 2. 事件研究：收益与超额两个数都要，分位不许补 0
def test_event_study_shows_returns_and_excess() -> None:
    study = _study()
    assert study.get("ok") is True
    body = "\n".join(P._event_study_lines(study))
    assert "AAA 篮子" in body and "BBB 篮子" in body
    for win in study.get("windows") or []:
        # 表头用显示名（t1_t3 → t1–t3），断言跟着走
        assert "%s " % P._WIN_LABEL.get(win["id"], win["id"]) in body
    assert "/" in body                      # 每格「收益/超额」
    assert "%" in body
    assert "## 分篮子超额" in _build(event_study=study)


def test_event_study_degraded_has_no_numbers() -> None:
    """缺价格 → degraded：只写缺什么，不出任何百分比。"""
    study = P.DetectivePanelProject()._event_study(
        {"event_day": "2026-10-10", "baskets": {"AAA 篮子": ["AAA"]}}, {})
    assert study.get("degraded") is True
    body = "\n".join(P._event_study_lines(study))
    assert "未产出" in body
    assert "%" not in body


def test_event_study_skipped_is_one_line() -> None:
    lines = P._event_study_lines(
        {"skipped": True, "reason": "未给 --prices，事件研究不跑"})
    assert len(lines) == 1
    assert "未运行" in lines[0]                 # 跳过与降级分两个词（#112 硬约束）


def test_event_study_pctile_none_is_dash_not_zero() -> None:
    raw = {"ok": True, "event_day": "2026-01-05",
           "windows": [{"id": "t0"}], "benchmark": {"symbol": "IDX"},
           "baskets": [{"name": "甲", "returns": {"t0": 0.012},
                        "excess": {"t0": 0.004}, "pctile": {"t0": None},
                        "missing": []}]}
    body = "\n".join(P._event_study_lines(raw))
    assert "| 甲 | 0 只 | +1.20% / +0.40% | — |" in body   # 表格式单元格
    assert "历史分位 < 5" in body                          # 表下口径注
    assert "0%" not in body.replace("+1.20%", "").replace("+0.40%", "")


def test_event_study_truncates_baskets() -> None:
    raw = {"ok": True, "event_day": "2026-01-05",
           "windows": [{"id": "t0"}], "benchmark": {"symbol": "IDX"},
           "baskets": [{"name": "B%d" % i, "returns": {"t0": 0.01},
                        "excess": {"t0": 0.005}, "pctile": {"t0": 0.4},
                        "missing": []} for i in range(12)]}
    body = "\n".join(P._event_study_lines(raw))
    assert "篮子共 12 个，下面只列前 8 个" in body
    assert "B7" in body and "B8" not in body


def test_event_study_max_baskets_from_config(monkeypatch, tmp_path) -> None:
    """`tool_roles.event_study.max_baskets` 控制截断，不用改代码（#112 问题 6）。"""
    import json

    cfg = {"tool_roles": {"event_study": {"name": "事件研究官", "path": "algo",
                                          "llm": False, "max_baskets": 2}}}
    path = tmp_path / "panel.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("PANEL_CONFIG", str(path))
    baskets = {"B%d" % i: ["AAA"] for i in range(5)}
    es = P.DetectivePanelProject()._event_study(
        {"prices": _prices(), "event_day": "2026-10-10", "baskets": baskets}, {})
    assert es["max_baskets"] == 2
    body = "\n".join(P._event_study_lines(es))
    assert "篮子共 5 个，下面只列前 2 个" in body
    assert "B1" in body and "B2" not in body


def test_event_study_max_baskets_bad_config_falls_back(monkeypatch, tmp_path) -> None:
    """配错（非正整数）回落缺省 8，不让一个笔误把整篇报告干掉。"""
    import json

    cfg = {"tool_roles": {"event_study": {"max_baskets": "八"}}}
    path = tmp_path / "panel.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("PANEL_CONFIG", str(path))
    baskets = {"B%d" % i: ["AAA"] for i in range(10)}
    es = P.DetectivePanelProject()._event_study(
        {"prices": _prices(), "event_day": "2026-10-10", "baskets": baskets}, {})
    assert es["max_baskets"] == 8


# ── 3. 情景权重：正常出数，降级不出数
def test_scenario_renders_weights() -> None:
    scen = P.DetectivePanelProject()._scenario({"scenarios": MATT}, {})
    assert scen.get("degraded") is False
    body = "\n".join(P._scenario_lines(scen))
    # 表格形态：情形为行、读法为列，末行是合成（#112 方案 C）
    assert "| 情形 | 概率 | 特有折价 | 竞争重排 | 总量冲击 |" in body
    assert "| A（书面不利结论） | 55% | 35.00% | 30.00% | 35.00% |" in body
    assert "| **合成** | 100% | **41.75%** | **30.00%** | **28.25%** |" in body
    assert "主导读法 **特有折价**（41.75%）" in body
    assert "敏感性" in body
    assert "不重算" in body                    # 口径注（C 的差别就在这）
    assert "## 情景合成与敏感性" in _build(scenario=scen)


def test_scenario_degraded_has_no_weights() -> None:
    """概率不合计 100% → degraded：只写问题，不摆权重表（摆出来会被当结论读）。"""
    bad = P.DetectivePanelProject()._scenario({"scenarios": [
        {"id": "A", "label": "只有一个情形", "prob": 0.9,
         "weights": {"读法甲": 0.5, "读法乙": 0.5}}]}, {})
    assert bad.get("degraded") is True
    body = "\n".join(P._scenario_lines(bad))
    assert "未产出" in body
    # 不摆权重表、不给主导读法：降级时这些数本身就是错的
    # （问题描述里的「情形概率合计 0.9000」是 problems 文本，不是渲染出的概率行）
    assert "合成权重" not in body
    assert "主导读法" not in body


def test_scenario_skipped_is_one_line() -> None:
    lines = P._scenario_lines(
        {"skipped": True, "reason": "未给 --scenarios，情景合成不跑"})
    assert len(lines) == 1 and "未运行" in lines[0]


# ── 4. 没传就不出节，且必须排在裁决之前
def test_absent_payloads_render_no_sections() -> None:
    md = _build()
    assert "## 分篮子超额" not in md
    assert "## 情景合成与敏感性" not in md


def test_sections_stay_before_verdict() -> None:
    md = _build(event_study=_study(),
                scenario=P.DetectivePanelProject()._scenario(
                    {"scenarios": MATT}, {}))
    assert md.index("## 分篮子超额") < md.index("## 裁决")
    assert md.index("## 情景合成与敏感性") < md.index("## 裁决")