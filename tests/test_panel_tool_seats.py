"""两个工具席（事件研究官 / 情景合成官）：能被 runtime 解析，缺数据时 degraded 不编数。

这里盯的不是"算得漂不漂亮"，而是三条底线：

1. 角色要真注册进 `role_specs()`——否则 tool 调用会"能力不存在"；
2. 缺价格 / 缺篮子 / 缺事件日 / 缺情形，一律 `degraded=True` 并写清缺什么，**不许用今天顶替事件日**；
3. `llm` 字段读配置 `tool_roles`，默认关（0 token），关着也照算。
"""
from __future__ import annotations

import datetime as dt

import pytest

from examples.detective_panel import project as P

#: MATT 报告那组数：A 0.55 / B 0.45，两情形下「特有折价」权重 0.35 / 0.50
MATT = [
    {"id": "A", "label": "书面不利结论", "prob": 0.55,
     "weights": {"特有折价": 0.35, "竞争重排": 0.30, "总量冲击": 0.35}},
    {"id": "B", "label": "施压辞职", "prob": 0.45,
     "weights": {"特有折价": 0.50, "竞争重排": 0.30, "总量冲击": 0.20}},
]


def _prices(days: int = 40) -> dict:
    """两条价格序列：AAA 每天 +1，BBB 每天 +0.5 —— 超额的方向是可算的。"""
    start = dt.date(2026, 10, 1)
    aaa, bbb = [], []
    for i in range(days):
        day = (start + dt.timedelta(days=i)).isoformat()
        aaa.append({"date": day, "close": 100.0 + i})
        bbb.append({"date": day, "close": 100.0 + i * 0.5})
    return {"AAA": aaa, "BBB": bbb}


@pytest.fixture()
def panel():
    return P.DetectivePanelProject()


def test_constants_declare_capability_and_action():
    assert P.EVENT_STUDY["capability"] == "event_study"
    assert P.EVENT_STUDY["action"] == "study"
    assert P.SCENARIO["capability"] == "scenario"
    assert P.SCENARIO["action"] == "compose"


def test_roles_are_registered(panel):
    """注册进 role_specs：capability 必须出现在角色表里，tool 调用才解析得到。"""
    caps = {spec.name for spec in panel.role_specs()}
    assert "event_study" in caps
    assert "scenario" in caps


def test_neither_seat_votes():
    """两个席都不进 participants（进了辩论席就会被逼着表态）。"""
    names = [p.get("capability") for p in P.participants()] if hasattr(P, "participants") else []
    assert "event_study" not in names
    assert "scenario" not in names


def test_event_study_requires_prices(panel):
    out = panel._event_study({}, {})
    assert out["ok"] is False and out["degraded"] is True
    assert "prices" in out["reason"]
    assert out["llm"] is False                      # 配置里默认关


def test_event_study_requires_baskets(panel):
    out = panel._event_study({"prices": _prices(), "event_day": "2026-11-10"}, {})
    assert out["ok"] is False and "篮子" in out["reason"]


def test_event_study_refuses_missing_event_day(panel):
    """事件日必须由调用方给——拿今天顶替会让整份研究变成"事后看图"。"""
    out = panel._event_study({"prices": _prices(),
                              "baskets": {"甲": ["AAA"], "乙": ["BBB"]}}, {})
    assert out["ok"] is False and "event_day" in out["reason"]


def test_event_study_computes_excess(panel):
    out = panel._event_study({"prices": _prices(), "event_day": "2026-11-10",
                              "baskets": {"甲": ["AAA"], "乙": ["BBB"]}}, {})
    assert out.get("ok") is not False
    assert [b["name"] for b in out["baskets"]] == ["甲", "乙"]
    assert out["windows"][0]["id"] == "t0"
    assert out["llm"] is False


def test_scenario_reproduces_matt_weights(panel):
    out = panel._scenario({"scenarios": MATT}, {})
    assert out["degraded"] is not True
    composite = out["compose"]["composite"]
    assert composite["特有折价"] == pytest.approx(0.4175, abs=1e-4)
    assert composite["竞争重排"] == pytest.approx(0.30, abs=1e-4)
    assert composite["总量冲击"] == pytest.approx(0.2825, abs=1e-4)
    assert out["sensitivity"]["base_dominant"] == "特有折价"
    assert out["llm"] is False


def test_scenario_requires_cases(panel):
    out = panel._scenario({}, {})
    assert out["ok"] is False and out["degraded"] is True
    assert "情形" in out["reason"]


def test_scenario_reports_bad_probabilities(panel):
    """概率合计不是 100% 时要报问题（合成会归一，但必须写出来）。"""
    bad = [{"id": "A", "prob": 0.7, "weights": {"甲": 1.0}},
           {"id": "B", "prob": 0.7, "weights": {"甲": 1.0}}]
    out = panel._scenario({"scenarios": bad}, {})
    assert out["degraded"] is True
    assert any("概率" in p for p in out["compose"]["problems"])