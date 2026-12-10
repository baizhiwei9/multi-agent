"""新闻类任务的四项检查：来源、时效、事实/推断分离、来源等级。

判据都是「机器能判 + 判不了就明说」：
  · 有数字却没来源 = FAIL（不是判不了）
  · 没有 as_of = 判不了（不默认新鲜）
  · 既没 claims.type 也没 facts/inference 两段 = 判不了
  · 无引用 = 判不了（来源等级无从判定）
"""
import datetime as dt

import multi_agent.frameworks.news  # noqa: F401  加载新闻框架以注册其判据与口径
from multi_agent.integrations import plan_accept, plan_audit, plan_profiles


def _crit(check, **kw):
    return {"id": "c1", "kind": "assert", "statement": "s", "check": check,
            "confidence": 0.9, **kw}


def _item(criteria, **kw):
    base = {"task_id": "NEWS", "criteria": criteria, "known_risk": False,
            "unverified": False, "confidence_cap": None, "fields": []}
    base.update(kw)
    return base


def _news(cites=True, age_days=0, inference=True, untyped=False, numbers=True):
    as_of = (dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
             - dt.timedelta(days=age_days)).strftime("%Y-%m-%d")
    art = {"as_of": as_of, "captured_at": as_of, "source": "公开报道", "degraded": False,
           "facts": {"n1": {"产能": 12.5, "source_level": 2}} if numbers
                    else {"n1": {"note": "无数字", "source_level": 2}}}
    if cites:
        art["citations"] = [
            dict({"url": "https://www.stats.gov.cn/sj/zxfb/2026",
                  "query": "统计局 产能 2026"}),
            dict({"url": "https://www.reuters.com/business/2026",
                  "query": "reuters capacity"}),
        ]
    if untyped:
        art["claims"] = [{"id": "k1", "text": "产能 12.5 万吨"}]
    elif inference:
        art["inference"] = ["下半年可能继续扩产"]
    return art


def test_source_url_required():
    ok = plan_accept.accept(
        {"fingerprint": "f", "items": [_item([_crit("source_url_required")])]},
        {"NEWS": _news()})
    assert ok["items"][0]["verdict"] == "PASS"

    no_cite = plan_accept.accept(
        {"items": [_item([_crit("source_url_required")])]}, {"NEWS": _news(cites=False)})
    assert no_cite["items"][0]["verdict"] == "FAIL", "有数字却没来源必须 FAIL"

    partial = _news()
    partial["citations"][0].pop("query")
    bad = plan_accept.accept({"items": [_item([_crit("source_url_required")])]},
                             {"NEWS": partial})
    assert bad["items"][0]["verdict"] == "FAIL"

    no_number = plan_accept.accept({"items": [_item([_crit("source_url_required")])]},
                                   {"NEWS": _news(cites=False, numbers=False)})
    assert no_number["items"][0]["verdict"] == "PASS", "无数字时不需要来源"


def test_freshness_window():
    fresh = plan_accept.accept(
        {"items": [_item([_crit("freshness_window", window_days=2)])]}, {"NEWS": _news()})
    assert fresh["items"][0]["verdict"] == "PASS"

    old = plan_accept.accept(
        {"items": [_item([_crit("freshness_window", window_days=2)])]},
        {"NEWS": _news(age_days=10)})
    assert old["items"][0]["verdict"] == "FAIL"
    assert old["items"][0]["criteria"][0]["evidence"]["age_days"] >= 9

    wide = plan_accept.accept(
        {"items": [_item([_crit("freshness_window", window_days=30)])]},
        {"NEWS": _news(age_days=10)})
    assert wide["items"][0]["verdict"] == "PASS"

    art = _news()
    art.pop("as_of")
    missing = plan_accept.accept(
        {"items": [_item([_crit("freshness_window")])]}, {"NEWS": art})
    assert missing["items"][0]["verdict"] == "UNJUDGEABLE", "没有 as_of 不许默认新鲜"


def test_fact_inference_split():
    ok = plan_accept.accept(
        {"items": [_item([_crit("fact_inference_split")])]}, {"NEWS": _news()})
    assert ok["items"][0]["verdict"] == "PASS"

    art = _news()
    art["facts"]["n1"]["展望"] = "预计明年扩产 20%"
    mixed = plan_accept.accept(
        {"items": [_item([_crit("fact_inference_split")])]}, {"NEWS": art})
    assert mixed["items"][0]["verdict"] == "FAIL"
    assert mixed["items"][0]["criteria"][0]["evidence"]["inference_phrasing_in_facts"]

    untyped = plan_accept.accept(
        {"items": [_item([_crit("fact_inference_split")])]}, {"NEWS": _news(untyped=True)})
    assert untyped["items"][0]["verdict"] == "FAIL"

    art = _news()
    art.pop("inference")
    art["claims"] = [{"id": "k1", "text": "x", "type": "fact"}]
    typed = plan_accept.accept(
        {"items": [_item([_crit("fact_inference_split")])]}, {"NEWS": art})
    assert typed["items"][0]["verdict"] == "PASS"

    art = _news()
    art.pop("inference")
    naked = plan_accept.accept(
        {"items": [_item([_crit("fact_inference_split")])]}, {"NEWS": art})
    assert naked["items"][0]["verdict"] == "UNJUDGEABLE"


def test_citation_tier():
    ok = plan_accept.accept(
        {"items": [_item([_crit("citation_tier", min_tier=2)])]}, {"NEWS": _news()})
    assert ok["items"][0]["verdict"] == "PASS"

    art = _news()
    art["citations"][1] = {"url": "https://someblog.example.com/post", "query": "q"}
    low = plan_accept.accept(
        {"items": [_item([_crit("citation_tier", min_tier=2)])]}, {"NEWS": art})
    assert low["items"][0]["verdict"] == "FAIL"
    assert low["items"][0]["criteria"][0]["evidence"]["below_min"]

    no_cite = plan_accept.accept(
        {"items": [_item([_crit("citation_tier")])]}, {"NEWS": _news(cites=False)})
    assert no_cite["items"][0]["verdict"] == "UNJUDGEABLE"


def test_debate_profile_now_freezable_and_strict():
    """debate 口径：判据全部可机器判（含 0.75 置信度的分歧度），派单前能冻结。"""
    draft = {"items": [{"task_id": "T1", "capability": "debate", "action": "run"}]}
    rec = plan_audit.gate(draft, profile="debate")
    assert rec["frozen"] is True, rec["reason"]
    checks = [c.get("check") for c in rec["contract"]["items"][0]["criteria"]
              if c.get("check")]
    for name in ("min_citations", "source_url_required", "freshness_window",
                 "fact_inference_split", "citation_tier"):
        assert name in checks
    assert "debate" in plan_profiles.names()

    # 同一份契约拿真实新闻产物验收：全绿 → PASS
    good = plan_accept.accept(rec, {"T1": _news()}, scores={"T1#c8": 0.5})
    assert good["delivery_status"] == "PASS", good["summary"]

    # 去掉来源 → FAIL；去掉 as_of → 判不了 → PASS_WITH_RISK（不是 PASS）
    bad = plan_accept.accept(rec, {"T1": _news(cites=False)})
    assert bad["delivery_status"] == "FAIL"
    art = _news()
    art.pop("as_of")
    unk = plan_accept.accept(rec, {"T1": art}, scores={"T1#c8": 0.5})
    assert unk["delivery_status"] == "PASS_WITH_RISK"
    assert unk["summary"]["unjudgeable"]