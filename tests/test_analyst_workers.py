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


def test_prompt_tells_researcher_who_and_what():
    """提示词必须写明“你是哪一位研究员、关注什么、全局信息怎么用”。"""
    seat = next(p for p in P.DETECTIVES if p["capability"] == "analyst_macro")
    prompt = P._prompt_for(seat, {"topic": "t", "evidence": {}, "round": 1})
    assert "你的身份" in prompt and "宏观" in prompt
    assert "证据包是全局面" in prompt
    assert "新闻是全市场抓的" in prompt
    assert "我的范围没有证据" in prompt


def _fake_llm(text: str):
    def _fake(profile, system, prompt):
        return {"text": text, "degraded": False, "model": "fake"}
    return _fake


def test_news_triage_scores_and_filters(monkeypatch):
    """新闻评估：模型打分后只留过线的，按重要性降序。"""
    items = [{"title": f"新闻{i}", "source": "x", "score": 3} for i in range(1, 6)]
    fake = _fake_llm('[{"i":1,"score":9,"impact":"bull","why":"降准直接放水"},'
                     '{"i":2,"score":4,"impact":"neutral","why":"行业例行数据"},'
                     '{"i":3,"score":7,"impact":"bear","why":"出口管制升级"}]')
    monkeypatch.setattr(P, "_ask_llm", fake)
    out = P.install().handlers()["news"]["triage"](
        {"items": items, "limit": 12, "min_score": 6, "topic": "t"}, {})
    assert out["degraded"] is False
    assert [it["title"] for it in out["kept"]] == ["新闻1", "新闻3"]
    assert out["kept"][0]["importance"] == 9.0
    assert out["dropped"] == 3


def test_news_triage_falls_back_when_model_missing(monkeypatch):
    """模型不可用：按上游分值兜底，明确标 degraded，不假装评估过。"""
    def _down(profile, system, prompt):
        return {"text": "", "degraded": True, "reason": "LLM_URL 未配置"}

    monkeypatch.setattr(P, "_ask_llm", _down)
    items = [{"title": "a", "score": 1}, {"title": "b", "score": 5}, {"title": "c", "score": 9}]
    out = P.install().handlers()["news"]["triage"]({"items": items, "limit": 2}, {})
    assert out["degraded"] is True and "未配置" in out["reason"]
    assert [it["title"] for it in out["kept"]] == ["c", "b"]


def test_flow_has_news_triage_lane():
    from multi_agent.observability.flow import FlowTrace

    scan = {"date": "2026-11-27", "events": [{"title": "x"}], "meta": {},
            "triage": {"scanned": 3, "kept": [{"title": "x", "importance": 9}],
                       "dropped": 2, "min_score": 6, "limit": 12, "degraded": False}}
    debate = {"rounds": 1, "participants": ["分析师·宏观"],
              "transcript": [{"round": 1, "speaker": "分析师·宏观", "text": "x"}],
              "decision": "MODIFY"}
    trace = FlowTrace.from_bundle(scan, {}, debate, topic="t")
    assert any(a[0] == "news" for a in trace.actors)
    assert any(m.dst == "news" and "评估" in m.label for m in trace.messages)
    assert any(m.src == "news" and "重要新闻" in m.label for m in trace.messages)


def test_news_batches_by_minutes():
    """新闻按 5 分钟窗口分批，空窗口不产批，未标时间的单独一批。"""
    evs = [{"title": "a", "published": "2026-11-27 20:40:10"},
           {"title": "b", "published": "2026-11-27 20:44:00"},
           {"title": "c", "published": "2026-11-27 21:02:00"},
           {"title": "d"}]
    batches = T._news_batches(evs, 5)
    assert [len(b) for b in batches] == [2, 1, 1]


def test_flow_views_then_debate_shape():
    from multi_agent.observability.flow import FlowTrace

    deb = {"flow_mode": "views_then_debate", "rounds": 3, "decision": "NEUTRAL",
           "views": [{"speaker": "分析师·宏观", "text": "x" * 20, "stance": "NEUTRAL"}],
           "debate": {"rounds": 3, "speeches": 6, "transcript": []},
           "manager_summary": {"text": "裁决：NEUTRAL"}, "judge": {"text": "裁决：NEUTRAL"}}
    trace = FlowTrace.from_bundle({"date": "2026-11-27", "meta": {}}, {}, deb, topic="t")
    ids = [a[0] for a in trace.actors]
    assert "supervisor" in ids and "challenger" in ids and "debate" in ids
    assert any(m.dst == "supervisor" and "汇总" in m.label for m in trace.messages)
    assert any(m.src == "challenger" for m in trace.messages)
    assert any(m.src == "report" for m in trace.messages)


def test_triage_disabled_config():
    from examples.detective_panel.panel_config import triage_cfg, flow_mode

    cfg = {"flow": "analyst_debate", "triage": {"enabled": False, "batch_minutes": 10}}
    assert triage_cfg(cfg)["enabled"] is False
    assert triage_cfg(cfg)["batch_minutes"] == 10
    assert flow_mode(cfg) == "analyst_debate"


def test_route_events_by_keywords():
    """Coordinator 按每人 keywords 分发；一条可命中多人，没命中给经理。"""
    from examples.detective_panel.panel_config import route_events

    specs = [{"id": "a_macro", "keywords": ["国常会", "降准"]},
             {"id": "a_ai", "keywords": ["算力", "大模型"]}]
    events = [{"title": "国常会部署资本市场"}, {"title": "算力订单回暖"},
              {"title": "足球比赛结果"}]
    routed, unmatched = route_events(events, specs)
    assert len(routed["a_macro"]) == 1 and len(routed["a_ai"]) == 1
    assert [e["title"] for e in unmatched] == ["足球比赛结果"]

    events2 = [{"title": "国常会提到算力与大模型"}]
    routed2, unmatched2 = route_events(events2, specs)
    assert len(routed2["a_macro"]) == 1 and len(routed2["a_ai"]) == 1 and not unmatched2


def test_kb_retrieve_reads_role_dir_and_ranks(tmp_path, monkeypatch):
    """每个角色的知识库：按议题检索，只取相关块；坏文件/不存在目录不报错。"""
    monkeypatch.setenv("KB_ROOTS", str(tmp_path))
    seat = {"capability": "analyst_macro", "name": "分析师·宏观", "kb": str(tmp_path)}
    (tmp_path / "policy.md").write_text("国常会部署资本市场，降准释放流动性", encoding="utf-8")
    (tmp_path / "irrelevant.md").write_text("足球比赛结果与转会消息", encoding="utf-8")
    (tmp_path / "ignore.bin").write_bytes(b"\x00\x01")
    text = P._kb_retrieve(seat, {"topic": "国常会后 A 股是否构筑底部"})
    assert "policy.md" in text and "国常会" in text and "ignore.bin" not in text
    missing = P._kb_retrieve({"capability": "x", "kb": str(tmp_path / "nope")}, {})
    assert "未注入" in missing and "不存在" in missing


def test_kb_small_dir_used_even_without_hit(tmp_path, monkeypatch):
    """岗位纪律类小目录即使没命中关键词也要注入，避免「配了从不生效」。"""
    monkeypatch.setenv("KB_ROOTS", str(tmp_path))
    seat = {"capability": "audit", "name": "审计", "kb": str(tmp_path)}
    (tmp_path / "rules.md").write_text("没有失效条件的结论一律驳回", encoding="utf-8")
    text = P._kb_retrieve(seat, {"topic": "半导体订单"})
    assert "rules.md" in text and "无关键词命中" in text


def test_kb_external_rag_cmd_contract(tmp_path, monkeypatch):
    """外部 RAG：stdin 收 JSON、stdout 回 chunks；命令坏了退回本地并标 degraded。"""
    monkeypatch.setenv("KB_ROOTS", str(tmp_path))
    import json as _json
    import sys as _sys
    import pathlib as _p

    kdir = tmp_path / "kbhome"
    kdir.mkdir()
    (kdir / "note.md").write_text("本地兜底内容：流动性观察", encoding="utf-8")
    script = tmp_path / "rag.py"
    script.write_text(
        "import json,sys\n"
        "req=json.load(sys.stdin)\n"
        "print(json.dumps({'chunks':[{'text':'外部RAG命中 '+req['role'],"
        "'source':'ext#1','score':0.9}]},ensure_ascii=False))\n",
        encoding="utf-8")
    cfg = {"kb": {"enabled": True, "dirs": {"audit": str(kdir)},
                  "rag": {"cmd": f"{_sys.executable} {script}", "top_k": 2,
                          "chunk_chars": 200, "max_chars": 500}}}
    seat = {"capability": "audit", "name": "审计", "kb": str(kdir)}
    # 直接走真实配置加载路径（PANEL_CONFIG 指向临时配置）
    import os
    old_env = os.environ.get("PANEL_CONFIG")
    cfg_path = tmp_path / "panel.json"
    cfg_path.write_text(_json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    os.environ["PANEL_CONFIG"] = str(cfg_path)
    try:
        text = P._kb_retrieve(seat, {"topic": "流动性"})
        assert "rag-cmd" in text and "外部RAG命中 audit" in text
        bad = {"kb": {"enabled": True, "dirs": {"audit": str(kdir)},
                      "rag": {"cmd": f"{_sys.executable} {tmp_path / 'missing.py'}"}}}
        cfg_path.write_text(_json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        text2 = P._kb_retrieve(seat, {"topic": "流动性"})
        assert "local-fallback" in text2 and "外部 RAG 不可用" in text2
        assert "本地兜底内容" in text2
    finally:
        if old_env is None:
            os.environ.pop("PANEL_CONFIG", None)
        else:
            os.environ["PANEL_CONFIG"] = old_env


def test_kb_cfg_and_dir_resolution():
    from examples.detective_panel.panel_config import kb_cfg, kb_dir

    raw = {"kb": {"enabled": True,
                  "dirs": {"supervisor": "kb/经理", "analyst_macro": "kb/宏观"},
                  "rag": {"top_k": 2, "chunk_chars": 200, "max_chars": 600}}}
    cfg = kb_cfg(raw)
    assert cfg["rag"]["top_k"] == 2 and cfg["rag"]["chunk_chars"] == 200
    assert kb_dir("supervisor", cfg=raw) == "kb/经理"
    assert kb_dir("analyst_macro", cfg=raw) == "kb/宏观"
    assert kb_dir("nobody", cfg=raw) == ""
    # 分析师条目自带 kb 时优先于 dirs
    specs = [{"id": "analyst_macro", "kb": "kb/自定义"}]
    assert kb_dir("analyst_macro", specs=specs, cfg=raw) == "kb/自定义"


def test_every_role_prompt_has_kb():
    """经理/审计/新闻研究员/席位提示词都带自己的知识库块。"""
    ev = {"market": {"上证指数": {"close": 3606.49}}}
    judge = P._judge_prompt({"topic": "国常会后是否构筑底部", "evidence": ev})
    assert "你的知识库（kb/经理" in judge
    audit = P._audit_prompt({"topic": "国常会后是否构筑底部", "evidence": ev})
    assert "你的知识库（kb/审计" in audit
    seat = next(s for s in P.DETECTIVES if s["capability"] == "analyst_macro")
    assert "你的知识库（kb/宏观" in P._prompt_for(seat, {"topic": "国常会 降准"})


def test_flow_views_has_audit_and_routing():
    from multi_agent.observability.flow import FlowTrace

    deb = {"flow_mode": "views_then_debate", "rounds": 2, "decision": "MODIFY",
           "views": [{"speaker": "分析师·宏观", "text": "x", "capability": "analyst_macro"}],
           "routing": {"matched": {"analyst_macro": 2}, "unmatched": ["别的"]},
           "debate": {"rounds": 2, "speeches": 4, "transcript": []},
           "audit": {"text": "审计结论：有条件通过"},
           "manager_summary": {"text": "裁决：MODIFY"}, "judge": {"text": "裁决：MODIFY"}}
    trace = FlowTrace.from_bundle({"date": "2026-11-27", "meta": {}}, {}, deb, topic="t")
    ids = [a[0] for a in trace.actors]
    assert "audit" in ids
    assert any(m.src == "audit" for m in trace.messages)
    assert any("分发事件" in m.label for m in trace.messages)


def test_panel_params_within_engine_participant_limit():
    """默认 panel_params 不能超过 engine 的 6 席上限（4 位分析师）。"""
    from examples.detective_panel.project import panel_params

    p = panel_params("t", {})
    assert len(p["participants"]) == 4
    assert {x["role"] for x in p["participants"]} == {"ANALYST"}
    assert len(p["participants"]) <= 6
    # 显式加辩手时才变 8；这 8 席不能再一次性提交给 debate/run（上限 6）
    assert len(panel_params("t", {}, with_debaters=True)["participants"]) == 8


def test_route_events_matches_body_text():
    """Coordinator 分发不能只看标题：正文命中也要派下去。"""
    from examples.detective_panel.panel_config import route_events

    specs = [{"id": "a_macro", "keywords": ["国常会"]}]
    events = [{"title": "市场快讯", "text": "国常会部署资本市场，提出稳市"}]
    routed, unmatched = route_events(events, specs)
    assert len(routed["a_macro"]) == 1 and not unmatched


def test_news_batches_accept_published_at():
    """真实取数回包用 published_at；分批不能把它全丢进“未标时间”一批。"""
    evs = [{"title": "a", "published_at": "2026-11-27 20:40:10"},
           {"title": "b", "published_at": "2026-11-27 20:44:00"},
           {"title": "c", "published_at": "2026-11-27 21:02:00"}]
    assert [len(b) for b in T._news_batches(evs, 5)] == [2, 1]


def test_triage_prompt_sees_body_and_time(monkeypatch):
    """triage 不能只把标题喂给模型：正文与 published_at 都要进 prompt。"""
    seen = {}

    def _fake(profile, system, prompt):
        seen["prompt"] = prompt
        return _fake_llm('[{"i":1,"score":9,"impact":"bull","why":"稳市"}]')(
            profile, system, prompt)

    monkeypatch.setattr(P, "_ask_llm", _fake)
    items = [{"title": "快讯", "text": "国常会部署资本市场，提出稳市",
              "published_at": "2026-11-27 20:44:00"}]
    out = P.install().handlers()["news"]["triage"](
        {"items": items, "limit": 12, "min_score": 6, "topic": "t"}, {})
    assert out["degraded"] is False
    assert "国常会部署资本市场" in seen["prompt"]
    assert "2026-11-27 20:44:00" in seen["prompt"]


def test_prompt_has_single_kb_header():
    """席位提示词只允许一个知识库表头（以前表头重复一次，白烧 token）。"""
    seat = next(s for s in P.DETECTIVES if s["capability"] == "analyst_macro")
    prompt = P._prompt_for(seat, {"topic": "国常会 降准"})
    assert prompt.count("你的知识库（") == 1
    assert "kb/宏观" in prompt


def test_same_agent_multi_role_keeps_own_kb(monkeypatch):
    """一个 Agent 绑多个角色：顺序 + 并发切换时，每个角色只拿自己的知识库。

    这里走真实注册表 `install().handlers()`（不是直接调 speak），
    因为“切换角色会不会串”最容易死在 handler 绑定上。
    """
    import threading

    proj = P.install()
    hs = proj.handlers()
    captured = []
    lock = threading.Lock()

    def fake_ask(profile, system, prompt):
        with lock:
            captured.append((system, prompt))
        return {"text": "立场：NEUTRAL\n依据：x\n证伪条件：y", "model": "fake"}

    monkeypatch.setattr(P, "_ask_llm", fake_ask)
    params = {"topic": "国常会后 A 股是否开始构筑底部", "round": 1,
              "evidence": {"market": {"上证指数": {"close": 3606.49}}},
              "assigned_events": [{"title": "国常会部署资本市场"}]}

    for cap in ("analyst_macro", "analyst_ai", "supervisor", "challenger",
                "audit"):
        act = "review" if cap == "audit" else ("verdict" if cap == "supervisor"
                                              else "brief" if cap.startswith("analyst")
                                              else "argue")
        hs[cap][act](params, {})

    def worker(cap):
        for _ in range(3):
            hs[cap]["brief"](params, {})

    threads = [threading.Thread(target=worker, args=(c,))
               for c in ("analyst_macro", "analyst_ai")]
    [t.start() for t in threads]
    [t.join() for t in threads]

    macro = [p for _, p in captured if "分析师·宏观" in p]
    ai = [p for _, p in captured if "分析师·AI" in p]
    assert len(macro) >= 4 and len(ai) >= 4
    for prompt in macro:
        assert "kb/宏观" in prompt and "kb/AI" not in prompt
    for prompt in ai:
        assert "kb/AI" in prompt and "kb/宏观" not in prompt
    managers = [p for _, p in captured if "你是 Supervisor（经理/终审）" in p]
    assert managers and all("kb/经理" in p for p in managers)
    audits = [p for _, p in captured if "你是**审计/风控**，不是经理" in p]
    assert audits and all("kb/审计" in p for p in audits)


def test_kb_guard_blocks_dir_escape(tmp_path, monkeypatch):
    """知识库目录越界（../、绝对路径出根）一律不注入，也不许把内容带进提示词。"""
    from examples.detective_panel import kb_guard

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("SECRET-CONTENT", encoding="utf-8")
    monkeypatch.setenv("KB_ROOTS", str(kb_guard.REPO_ROOT / "kb"))

    text = P._kb_retrieve({"capability": "x", "kb": str(outside)}, {"topic": "t"})
    assert "SECRET-CONTENT" not in text
    assert "未注入" in text and "越界" in text

    rel = P._kb_retrieve({"capability": "x", "kb": "../../etc"}, {"topic": "t"})
    assert "未注入" in rel and "passwd" not in rel


def test_kb_guard_symlink_escape_blocked(tmp_path, monkeypatch):
    """符号链接也先 resolve 再判：指向允许根之外的链接不能读。"""
    from examples.detective_panel import kb_guard

    root = tmp_path / "kbroot"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("SECRET2", encoding="utf-8")
    link = root / "sneaky"
    link.symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("KB_ROOTS", str(root))

    text = P._kb_retrieve({"capability": "x", "kb": str(link)}, {"topic": "t"})
    assert "SECRET2" not in text and "未注入" in text


def test_kb_role_lock_per_role_and_concurrent_safe():
    """同一角色一把锁、不同角色不共用；并发读同一目录不炸、内容完整。"""
    import threading
    from examples.detective_panel import kb_guard

    assert kb_guard.role_lock("analyst_macro") is kb_guard.role_lock("analyst_macro")
    assert kb_guard.role_lock("analyst_macro") is not kb_guard.role_lock("analyst_ai")

    seat = {"capability": "analyst_macro", "kb": "kb/宏观"}
    out, lock = [], threading.Lock()

    def run():
        for _ in range(5):
            got = P._kb_retrieve(seat, {"topic": "国常会 降准"})
            with lock:
                out.append(got)

    threads = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(out) == 20
    assert all("kb/宏观" in t and "政策传导笔记" in t for t in out)


def test_panel_prompts_share_byte_identical_prefix():
    """前缀缓存的前提：所有角色提示词的前缀逐字节一致，角色内容都排在后半段。"""
    ev = {"market": {"上证指数": {"close": 3606.49, "chg_pct": 0.62}},
          "calendar": [{"date": "2026-11-30", "event": "MSCI 调仓"}]}
    macro = next(s for s in P.DETECTIVES if s["capability"] == "analyst_macro")
    ai = next(s for s in P.DETECTIVES if s["capability"] == "analyst_ai")
    params = {"topic": "国常会后 A 股是否开始构筑底部", "evidence": ev, "round": 1}
    p_macro = P._prompt_for(macro, params)
    p_ai = P._prompt_for(ai, params)
    judge = P._judge_prompt(params)
    audit = P._audit_prompt(params)

    def common(a: str, b: str) -> int:
        n = 0
        for x, y in zip(a, b):
            if x != y:
                break
            n += 1
        return n

    shared = "\n".join(P._shared_prefix(
        params["topic"], P.evidence_text(ev)))
    # 三个角色的公共前缀至少覆盖整段共享块
    assert common(p_macro, p_ai) >= len(shared)
    assert common(p_macro, judge) >= len(shared)
    assert common(p_macro, audit) >= len(shared)
    # 角色身份必须出现在共享块之后，不能混进前缀
    assert p_macro.index("你的身份") > len(shared)
    assert p_ai.index("你的身份") > len(shared)


def test_panel_system_is_shared(monkeypatch):
    """system 必须全员一致，否则服务端前缀缓存命中不了。"""
    seen = []

    def fake_ask(profile, system, prompt):
        seen.append((system, prompt))
        return {"text": "立场：NEUTRAL\n依据：x\n证伪条件：y"}

    monkeypatch.setattr(P, "_ask_llm", fake_ask)
    ev = {"market": {"上证指数": {"close": 3606.49}}}
    for cap in ("analyst_macro", "analyst_ai"):
        seat = next(s for s in P.DETECTIVES if s["capability"] == cap)
        P.speak(seat, {"topic": "t", "evidence": ev, "round": 1})
    P.verdict({"topic": "t", "evidence": ev, "transcript": "x"})
    systems = {s for s, _ in seen}
    assert systems == {P.PANEL_SYSTEM}


def test_usage_normalized_from_provider_fields():
    """usage 字段三种口径都认：DeepSeek 缓存命中、OpenAI cached_tokens、缺失。"""
    from multi_agent.integrations.llm import _usage_of

    deepseek = _usage_of({"usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                    "prompt_cache_hit_tokens": 80,
                                    "prompt_cache_miss_tokens": 20}})
    assert deepseek["cached_tokens"] == 80 and deepseek["cache_miss_tokens"] == 20
    openai = _usage_of({"usage": {"prompt_tokens": 50,
                                  "prompt_tokens_details": {"cached_tokens": 30}}})
    assert openai["cached_tokens"] == 30
    assert _usage_of({}) == {}


def test_report_shows_cache_hit_rate():
    """报告要能看到前缀缓存命中率，端点没回 usage 时如实说无法核对。"""
    proj = P.DetectivePanelProject()
    panel = {"mode": "panel", "decision": "MODIFY", "transcript": [], "judge": {},
             "chars_used": 1, "tokens_used": 2, "stopped_reason": "views_then_debate"}
    md = proj._build({"topic": "t", "panel": panel,
                      "usage": {"prompt_tokens": 1000, "cached_tokens": 800,
                                "completion_tokens": 50}}, {})["markdown"]
    assert "缓存与用量（前缀缓存）" in md
    assert "缓存命中 800" in md and "命中率 80%" in md

    md2 = proj._build({"topic": "t", "panel": panel, "usage": {}}, {})["markdown"]
    assert "缓存与用量（前缀缓存）" not in md2
