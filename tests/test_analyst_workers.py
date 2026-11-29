"""行业分析师席位：两位（电子/医药）与 Supervisor 同一 worker，且不预设立场。"""
from __future__ import annotations

import pytest

from examples.detective_panel import project as P
import trade_agent as T


def test_analyst_seats_declared_from_registry():
    """研究员库：电子/医药/宏观/AI 四个能力都注册，都是 ANALYST 侧。"""
    names = [p["name"] for p in P.DETECTIVES]
    seats = [p for p in P.DETECTIVES if "分析师" in p["name"]]
    caps = {s["capability"] for s in seats}
    assert {"analyst_electronics", "analyst_pharma",
            "analyst_macro", "analyst_ai"} <= caps
    assert all(s.get("side") == "ANALYST" for s in seats)
    assert sum("分析师" in n for n in names) == len(seats) == 4


def test_analyst_prompt_is_neutral():
    seat = next(p for p in P.DETECTIVES if "电子" in p["name"])
    prompt = P._prompt_for(seat, {"topic": "t", "evidence": {}, "round": 1})
    assert "行业分析师" in prompt and "不预设立场" in prompt
    # 不写成“你这一席负责反对”
    assert "负责**反对**" not in prompt


def test_manifests_include_analysts_on_same_worker():
    caps = {m["name"] for m in P.install().manifests()}
    assert {"analyst_electronics", "analyst_pharma", "supervisor"} <= caps


def test_trade_agent_default_is_analysts_only():
    """默认只要研究员（不带正/反方帽子）；人数从配置来。"""
    assert T.PARTICIPANTS is T.ANALYST_SEATS
    caps = {p["capability"] for p in T.PARTICIPANTS}
    assert {"analyst_electronics", "analyst_pharma"} <= caps
    assert "analyst_macro" in caps and "analyst_ai" in caps
    assert not any("正方" in p["name"] or "反方" in p["name"] for p in T.PARTICIPANTS)


def test_pick_analysts_by_name_or_id():
    """想用哪个研究员就用哪个：--analysts 宏观,AI 或 id 都能选，写错直接报错。"""
    from examples.detective_panel.panel_config import active_specs

    picked = active_specs({}, ["宏观", "analyst_ai"])
    assert [s["id"] for s in picked] == ["analyst_macro", "analyst_ai"]
    only = active_specs({"active": ["分析师·医药"],
                         "analysts": [s for s in __import__(
                             "examples.detective_panel.panel_config",
                             fromlist=["analyst_specs"]).analyst_specs()]}, None)
    assert [s["id"] for s in only] == ["analyst_pharma"]
    try:
        active_specs({}, ["军工"])
    except SystemExit as exc:
        assert "找不到研究员" in str(exc)
    else:
        raise AssertionError("未知研究员应当报错")


def test_with_debaters_adds_four():
    assert len(T.DEBATER_SEATS) == 4
    caps = {p["capability"] for p in T.DEBATER_SEATS}
    assert caps == {"bull_policy", "bull_flow", "bear_valuation", "bear_memory"}


def test_sector_snapshot_marks_missing(monkeypatch):
    def fake(sym):
        if sym == "sh512010":
            raise RuntimeError("boom")
        return [(f"2026-11-{i + 1:02d}", 100.0 + i, None) for i in range(30)]

    monkeypatch.setattr(T, "_sina_series", fake)
    out = T.sector_snapshot()
    assert out["items"]["电子（半导体）"]["above_ma20"] is True
    assert "医药" in out["missing"]


def test_flow_draws_each_seat_three_rounds_and_reporter():
    """每位 Worker 与 Debate 至少三轮（逐轮有派题/回言），且消息交给 Reporter。"""
    from multi_agent.observability.flow import FlowTrace

    parts = ["正方·政策与基本面", "正方·资金与技术", "分析师·电子",
             "分析师·医药", "反方·估值与盈利", "反方·历史与情绪反证"]
    transcript = [{"round": r, "speaker": p, "stance": "BULL", "text": "x" * 40}
                  for r in (1, 2, 3) for p in parts]
    debate = {"rounds": 3, "participants": parts, "transcript": transcript,
              "speeches": 18, "decision": "MODIFY", "judge": {"text": "裁决：NEUTRAL"}}
    trace = FlowTrace.from_bundle({"date": "2026-11-27", "events": [], "meta": {}},
                                  {"spot": {}}, debate, topic="t")

    seats = [a for a in trace.actors if a[0].startswith("seat")]
    assert len(seats) == 6
    for aid, _ in seats:
        req = [m for m in trace.messages if m.src == "debate" and m.dst == aid]
        ret = [m for m in trace.messages if m.src == aid and m.dst == "debate"]
        assert len(req) == 3 and len(ret) == 3          # 三轮逐轮都有往返
        assert [m.loop for m in req] == ["R1", "R2", "R3"]

    assert any(m.dst == "report" for m in trace.messages)   # 图里有 Reporter
    assert any(m.src == "report" and m.dst == "trade" for m in trace.messages)
    labels = [m.label for m in trace.messages]
    assert "Markdown 报告" in labels


def test_report_contains_message_flow():
    from multi_agent.observability.flow import FlowTrace
    from examples.detective_panel.project import install

    debate = {"rounds": 3, "participants": ["正方·政策与基本面"],
              "transcript": [{"round": r, "speaker": "正方·政策与基本面",
                              "stance": "BULL", "text": "x"} for r in (1, 2, 3)],
              "speeches": 3, "decision": "MODIFY", "judge": {"text": "裁决：BULL"}}
    trace = FlowTrace.from_bundle({"date": "2026-11-27", "meta": {}}, {},
                                  debate, topic="t")
    md = install().reporter().build({
        "title": "t", "subject": "s", "topic": "t", "panel": debate,
        "evidence": {}, "flow": {"rows": trace.as_rows(),
                                 "actors": list(trace.actors),
                                 "rounds": 3, "image": "flow.jpg"}})
    assert "消息流程图" in md and "× 3 轮" in md
    assert "Hub → Reporter" in md and "flow_trace.json" in md


def test_plan_debates_modes():
    """几场 debate 由配置决定：per_seat / 整数 N / 显式 sessions，都不用改代码。"""
    seats = list(T.ANALYST_SEATS)
    per = T.plan_debates({"debates": "per_seat"}, seats)
    assert [s["name"] for s in per] == ["Debate·电子", "Debate·医药",
                                       "Debate·宏观", "Debate·AI"]
    assert all(len(s["seats"]) == 1 for s in per)

    one = T.plan_debates({"debates": 1}, seats)
    assert len(one) == 1 and len(one[0]["seats"]) == len(seats)

    two = T.plan_debates({"debates": 2}, seats)
    assert len(two) == 2 and sum(len(s["seats"]) for s in two) == len(seats)

    fixed = T.plan_debates({"sessions": [{"name": "电子场", "seats": ["analyst_electronics"]}]},
                           seats)
    assert len(fixed) == 1 and fixed[0]["name"] == "电子场"


def test_flow_multi_debate_and_manager_summary():
    """两场 debate 各画一条泳道；讨论完有向经理（Supervisor）汇报再出报告的链路。"""
    from multi_agent.observability.flow import FlowTrace

    seats = ["分析师·电子", "分析师·医药"]
    transcript = [{"round": r, "speaker": name, "stance": "BULL", "text": "x" * 30,
                   "debate": f"Debate·{name.split('·')[-1]}"}
                  for name in seats for r in (1, 2, 3)]
    debate = {"rounds": 3, "participants": seats, "transcript": transcript,
              "decision": "MODIFY", "judge": {"text": "裁决：NEUTRAL"},
              "debates": [
                  {"name": "Debate·电子", "seats": ["分析师·电子"], "rounds": 3,
                   "speeches": 3, "decision": "APPROVE", "judge": "裁决：BULL"},
                  {"name": "Debate·医药", "seats": ["分析师·医药"], "rounds": 3,
                   "speeches": 3, "decision": "MODIFY", "judge": "裁决：NEUTRAL"}]}
    trace = FlowTrace.from_bundle({"date": "2026-11-27", "meta": {}}, {}, debate, topic="t")

    debates = [a for a in trace.actors if a[0].startswith("debate")]
    assert len(debates) == 2
    for d_id, _ in debates:
        assert any(m.src == d_id and m.label.startswith("派题") for m in trace.messages)
    # 讨论完 → 经理汇总 → 报告
    assert any(m.dst == "supervisor" and "汇总" in m.label for m in trace.messages)
    assert any(m.src == "supervisor" and "经理" in m.label for m in trace.messages)
    assert any(m.dst == "report" for m in trace.messages)


def test_analyst_count_comes_from_config():
    """分析师人数 = 配置里 analysts 的条数：加到 3 位不用改任何代码。"""
    from examples.detective_panel import panel_config as PC

    cfg = {"analysts": [
        {"id": "analyst_electronics", "name": "电子", "sector": "电子", "etf": "sz159995"},
        {"id": "analyst_pharma", "name": "医药", "sector": "医药", "etf": "sh512010"},
        {"id": "analyst_defense", "name": "军工", "sector": "军工", "etf": "sh512660"}]}
    specs = PC.analyst_specs(cfg)
    assert [s["id"] for s in specs] == ["analyst_electronics", "analyst_pharma",
                                        "analyst_defense"]
    assert len(PC.sector_etfs(cfg)) == 3
    assert sum(1 for cap in [s["id"] for s in specs]) == 3
