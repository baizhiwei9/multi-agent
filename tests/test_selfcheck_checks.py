"""自测暴露出的检查：事件日期一致性、行业排名三项与 industry 口径。

这些用例来自 2026-12-10 的真实任务（政治局会议分析、当日行业盘面），
不是为凑覆盖率写的：每一条都对应一次实际踩到的坑。
"""
import datetime as dt

import multi_agent.frameworks.news  # noqa: F401  加载新闻框架以注册其判据与口径
from multi_agent.integrations import plan_accept, plan_audit, plan_profiles


def _crit(check, **kw):
    return {"id": "c1", "kind": "assert", "statement": "s", "check": check,
            "confidence": 0.9, **kw}


def _wrap(criteria, artifacts, **kw):
    item = {"task_id": "T", "criteria": criteria, "known_risk": False,
            "unverified": False, "confidence_cap": None, "fields": []}
    return plan_accept.accept({"fingerprint": "f", "items": [item]}, {"T": artifacts}, **kw)


# ── 事件日期：ISO 与中文写法都要认，写错日期要 FAIL
def test_event_date_accepts_iso_and_chinese_forms():
    crit = _crit("event_date_consistency")
    ok = _wrap([crit], {"event_date": "2026-12-07",
                        "facts": [{"text": "中共中央政治局于2026年12月7日召开会议"}]})
    assert ok["items"][0]["verdict"] == "PASS", ok["items"][0]["criteria"][0]["evidence"]

    cn = _wrap([crit], {"event_date": "2026年12月7日",
                        "facts": [{"text": "会议12月7日召开"}]})
    assert cn["items"][0]["verdict"] == "PASS"

    wrong = _wrap([crit], {"event_date": "2026-12-07",
                           "facts": [{"text": "会议12月9日召开"}]})
    assert wrong["items"][0]["verdict"] == "FAIL"
    assert wrong["items"][0]["criteria"][0]["evidence"]["mismatched"]

    missing = _wrap([crit], {"facts": [{"text": "会议召开"}]})
    assert missing["items"][0]["verdict"] == "UNJUDGEABLE"


# ── 行业排名三项
def _rank_art(**kw):
    # 全正收益（普涨日场景）：这样「涨幅最小」标签才与符号一致
    items = [{"name": f"行业{i}", "pct": 5 - i * 0.1,
              "net_inflow": 1.0} for i in range(40)]
    top = items[:5]
    bottom = sorted(items, key=lambda r: r["pct"])[:5]
    art = {"as_of": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d"),
           "source": "新浪行业板块", "items": items, "top": top, "bottom": bottom}
    art.update(kw)
    return art


def test_rank_complete():
    ok = _wrap([_crit("rank_complete", min=30)], _rank_art())
    assert ok["items"][0]["verdict"] == "PASS"

    short = _wrap([_crit("rank_complete", min=30)], _rank_art(items=[{"name": "A", "pct": 1}],
                                                             top=[], bottom=[]))
    assert short["items"][0]["verdict"] == "FAIL"

    broken = _rank_art()
    broken["items"][0]["pct"] = None
    assert _wrap([_crit("rank_complete")], broken)["items"][0]["verdict"] == "FAIL"


def test_rank_disjoint():
    dup = _rank_art()
    dup["bottom"] = dup["top"][:3] + dup["bottom"][3:]
    rec = _wrap([_crit("rank_disjoint")], dup)
    assert rec["items"][0]["verdict"] == "FAIL"
    assert rec["items"][0]["criteria"][0]["evidence"]["overlap"]

    no_lists = _rank_art()
    no_lists.pop("top")
    assert _wrap([_crit("rank_disjoint")], no_lists)["items"][0]["verdict"] == "UNJUDGEABLE"


def test_pct_sanity():
    assert _wrap([_crit("pct_sanity")], _rank_art())["items"][0]["verdict"] == "PASS"

    unsorted = _rank_art()
    unsorted["top"] = list(reversed(unsorted["top"]))
    rec = _wrap([_crit("pct_sanity")], unsorted)
    assert rec["items"][0]["verdict"] == "FAIL"
    assert any("降序" in p for p in rec["items"][0]["criteria"][0]["evidence"]["problems"])

    extreme = _rank_art()
    extreme["items"][0]["pct"] = 99
    assert _wrap([_crit("pct_sanity")], extreme)["items"][0]["verdict"] == "FAIL"


# ── industry 口径：原样拒派、接上口径后能冻结并验过
def _industry_draft():
    fields = [{"key": "pct", "domain": "datahub.stock"},
              {"key": "net_inflow", "domain": "datahub.stock"}]
    return {"items": [
        {"task_id": "I1", "capability": "industry_data", "action": "fetch",
         "fields": fields, "outputs": ["items", "as_of"]},
        {"task_id": "I2", "capability": "industry_rank", "action": "rank",
         "depends_on": ["I1"], "inputs": {"from": [{"task": "I1", "field": "items"}]},
         "fields": fields, "outputs": ["top", "bottom"]},
        {"task_id": "I3", "capability": "report", "action": "build",
         "depends_on": ["I2"], "inputs": {"from": [{"task": "I2", "field": "top"}]},
         "outputs": ["markdown"]},
    ]}


def test_industry_profile_is_registered_and_role_aware():
    assert "industry" in plan_profiles.names()
    prof = plan_profiles.get("industry")
    fetch = prof.default_criteria({"action": "fetch", "outputs": ["items", "as_of"]})
    rank = prof.default_criteria({"action": "rank", "outputs": ["top", "bottom"]})
    report = prof.default_criteria({"action": "build", "outputs": ["markdown"]})
    assert {"rank_complete", "domain_routing", "time_anchors"} <= {c.get("check") for c in fetch}
    assert {"rank_disjoint", "pct_sanity", "flow_divergence", "label_sign"} \
        <= {c.get("check") for c in rank}
    assert [c.get("check") for c in report] == ["provenance_fields"]


def test_industry_default_refuses_without_profile():
    rec = plan_audit.gate(_industry_draft(), profile="default")
    assert rec["frozen"] is False
    assert any(f["code"] == "acceptance_missing" for f in rec["verdicts"][0]["findings"])

    prof = plan_audit.gate(_industry_draft(), profile="industry")
    assert prof["frozen"] is True
    assert prof["summary"]["criteria_coverage"] == 1.0

    art = _rank_art()
    art = {**art, "expected_count": len(art["items"]),
           "sources": {"datahub.stock": {"provider": "datahub", "available": True}},
           "labels": {"top": "涨幅前五", "bottom": "涨幅最小"},
           "captured_at": art["as_of"], "degraded": False}
    prof_gate = plan_audit.gate(_industry_draft(), profile="industry")
    assert prof_gate["frozen"] is True
    assert prof_gate["summary"]["criteria_coverage"] == 1.0

    report = {**art, "markdown": "# 行业"}
    out = plan_accept.accept(prof_gate, {"I1": art, "I2": art, "I3": report})
    assert out["delivery_status"] in ("PASS", "PASS_WITH_RISK"), out["summary"]