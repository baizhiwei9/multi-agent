"""域边界与政策会议口径：DataHub 只装股票/期货/期权，其余是 ak-data 的补集。

这些用例对应 2026-12-10 的真实模拟跑：
  · 行业要「行情（datahub.stock）+ 产能利用率/工业增加值（ak_data.edb）」两个域拼，
    放错域就是错，缺域回执判不了；
  · 普涨日不能把「涨幅最小」写成「下跌」；
  · 涨但资金净流出判低置信（披露），不是通过；
  · 政策会议拿不到通稿原文判不了，不许当通过。
"""
import datetime as dt

import multi_agent.frameworks.news  # noqa: F401  加载新闻框架以注册其判据与口径
from multi_agent.frameworks.news import checks as news_checks
from multi_agent.integrations import plan_accept, plan_audit, plan_profiles


def _crit(check, **kw):
    return {"id": "c1", "kind": "assert", "statement": "s", "check": check,
            "confidence": 0.9, **kw}


def _item(criteria, fields=None, **kw):
    base = {"task_id": "T", "criteria": criteria, "known_risk": False,
            "unverified": False, "confidence_cap": None, "fields": fields or []}
    base.update(kw)
    return base


def _run(criteria, artifact, fields=None):
    return plan_accept.accept({"fingerprint": "f", "items": [_item(criteria, fields)]},
                              {"T": artifact})


def _today():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")


# ── 域路由：行情走 datahub，产能/工业走 ak_data，放错即错
_FIELDS_OK = [{"key": "pct", "domain": "datahub.stock"},
              {"key": "net_inflow", "domain": "datahub.stock"},
              {"key": "cap_util", "domain": "ak_data.edb"}]


def test_domain_routing_pass_and_wrong_domain():
    art = {"as_of": _today(), "captured_at": _today(),
           "sources": {"datahub.stock": {"provider": "datahub"},
                       "ak_data.edb": {"provider": "ak_data"}},
           "items": [{"name": "旅游", "pct": 5.89, "net_inflow": 6.5}],
           "cap_util": 74.2}
    ok = _run([_crit("domain_routing")], art, _FIELDS_OK)
    assert ok["items"][0]["verdict"] == "PASS"

    wrong = {**art, "sources": {"datahub.stock": {"provider": "ak_data"},
                                "ak_data.edb": {"provider": "ak_data"}}}
    rec = _run([_crit("domain_routing")], wrong, _FIELDS_OK)
    assert rec["items"][0]["verdict"] == "FAIL", "行情由 ak_data 提供就是放错域"
    assert rec["items"][0]["criteria"][0]["evidence"]["wrong_domain"]

    missing = {**art, "sources": {"datahub.stock": {"provider": "datahub"}}}
    rec2 = _run([_crit("domain_routing")], missing, _FIELDS_OK)
    assert rec2["items"][0]["verdict"] == "UNJUDGEABLE", "缺基本面域回执时不许拿行情冒充"
    assert rec2["items"][0]["criteria"][0]["evidence"]["missing_domain"]


# ── 资金背离：低置信披露，不是通过也不是失败
def test_flow_divergence_is_low_confidence():
    art = {"items": [{"name": "通信服务", "pct": 1.47, "net_inflow": -15.67},
                     {"name": "旅游", "pct": 5.89, "net_inflow": 6.51}]}
    rec = _run([_crit("flow_divergence")], art)
    assert rec["items"][0]["verdict"] == "LOW_CONFIDENCE"
    assert rec["delivery_status"] == "PASS_WITH_RISK"
    assert rec["items"][0]["criteria"][0]["evidence"]["divergence"][0]["name"] == "通信服务"

    clean = {"items": [{"name": "旅游", "pct": 5.89, "net_inflow": 6.51}]}
    assert _run([_crit("flow_divergence")], clean)["items"][0]["verdict"] == "PASS"


# ── 标签与符号一致：普涨日不能写「下跌」
def test_label_sign_consistency():
    art = {"bottom": [{"name": "环境治理", "pct": 1.35}, {"name": "纺织", "pct": 1.37}],
           "labels": {"bottom": "跌幅最小"}}
    rec = _run([_crit("label_sign")], art)
    assert rec["items"][0]["verdict"] == "FAIL"
    assert "为正收益" in rec["items"][0]["criteria"][0]["evidence"]["reason"]

    art["labels"] = {"bottom": "涨幅最小"}
    assert _run([_crit("label_sign")], art)["items"][0]["verdict"] == "PASS"

    down = {"bottom": [{"name": "A", "pct": -2.0}], "labels": {"bottom": "下跌"}}
    assert _run([_crit("label_sign")], down)["items"][0]["verdict"] == "PASS"


# ── 转述层级与通稿原文
def _policy_art(**kw):
    art = {"as_of": "2026-12-10", "captured_at": "2026-12-10", "event_date": "2026-12-07",
           "source": "央广网", "degraded": False,
           "facts": [{"id": "f1", "text": "会议于2026年12月7日召开", "source_level": 2,
                      "url": "https://www.cnr.cn/a", "query": "政治局会议 12月7日"}],
           "inference": [], "citations": [
               {"url": "https://www.cnr.cn/a", "query": "政治局会议 12月7日"},
               {"url": "https://politics.gmw.cn/2026-12/09/content_39146471.htm",
                "query": "中央政治局会议 分析研究2027年经济工作"}]}
    art.update(kw)
    return art


def test_source_level_blocks_institution_views_in_facts():
    ok = _run([_crit("source_level", max_level=2)], _policy_art())
    assert ok["items"][0]["verdict"] == "PASS"

    bad = _policy_art(facts=[{"id": "f2", "text": "券商认为将降息", "source_level": 3,
                              "url": "https://x", "query": "q"}])
    rec = _run([_crit("source_level", max_level=2)], bad)
    assert rec["items"][0]["verdict"] == "FAIL"

    naked = _policy_art(facts=[{"id": "f3", "text": "会议召开"}])
    assert _run([_crit("source_level")], naked)["items"][0]["verdict"] == "UNJUDGEABLE"


def test_full_text_required():
    no_url = _run([_crit("full_text_required")], _policy_art())
    assert no_url["items"][0]["verdict"] == "UNJUDGEABLE", "只有转述时必须显式判不了"

    good = _run([_crit("full_text_required")],
                _policy_art(full_text_url="https://www.gov.cn/yaowen/20261207.htm",
                            citations=[{"url": "https://www.gov.cn/yaowen/20261207.htm",
                                        "query": "政治局会议 通稿"}]))
    assert good["items"][0]["verdict"] == "PASS"

    bad = _run([_crit("full_text_required")],
               _policy_art(full_text_url="https://blog.example.com/post"))
    assert bad["items"][0]["verdict"] == "FAIL"


def test_time_anchors():
    ok = _run([_crit("time_anchors", window_days=1)], _policy_art())
    assert ok["items"][0]["verdict"] == "PASS"

    stale = _run([_crit("time_anchors", window_days=1)],
                 _policy_art(as_of="2026-12-10", captured_at="2026-12-01"))
    assert stale["items"][0]["verdict"] == "FAIL"
    assert stale["items"][0]["criteria"][0]["evidence"]["problems"]

    future = _run([_crit("time_anchors", window_days=1)],
                  _policy_art(event_date="2026-12-20", captured_at="2026-12-10"))
    assert future["items"][0]["verdict"] == "FAIL"

    missing = _run([_crit("time_anchors")], _policy_art(captured_at=None))
    assert missing["items"][0]["verdict"] == "UNJUDGEABLE"


# ── 口径：行业按域拼，政策会议必须原文
def test_industry_profile_uses_two_domains():
    assert "industry" in plan_profiles.names()
    prof = plan_profiles.get("industry")
    fetch = prof.default_criteria({"action": "fetch", "outputs": ["items", "as_of"]})
    checks = {c.get("check") for c in fetch}
    assert {"rank_complete", "domain_routing", "time_anchors"} <= checks
    rank = prof.default_criteria({"action": "rank", "outputs": ["top", "bottom"]})
    assert {"flow_divergence", "label_sign"} <= {c.get("check") for c in rank}


def test_policy_meeting_profile_gate_and_accept():
    assert "policy_meeting" in plan_profiles.names()
    draft = {"items": [{"task_id": "P1", "capability": "news_extract",
                        "action": "extract", "outputs": ["facts", "inference"]}]}
    rec = plan_audit.gate(draft, profile="policy_meeting")
    assert rec["frozen"] is True
    checks = {c.get("check") for c in rec["contract"]["items"][0]["criteria"]}
    assert {"event_date_consistency", "full_text_required", "source_level"} <= checks

    # 只有转述：验收不是 PASS，而是 PASS_WITH_RISK（判不了原文）
    acc = plan_accept.accept(rec, {"P1": _policy_art()})
    assert acc["delivery_status"] == "PASS_WITH_RISK"
    assert acc["summary"]["unjudgeable"] == ["P1"]


def test_full_text_domain_uses_host_suffix():
    """官方源判定必须按 host 后缀：子域放行，lookalike 域与转载站拦下。

    真实取数里通稿落在 news.cn 的分社子域（如 gs.news.cn），子串判定会把
    `fakegov.cn.evil.com` 也当官方；这里把两头都钉住。
    """
    # 走真实链路生成契约（判据要带 kind/machine_judgable，手搓判据会被判「不可机器判定」）
    rec = plan_audit.gate({"items": [{"task_id": "P1", "capability": "news_extract",
                                      "action": "extract", "outputs": ["facts", "inference"]}]},
                          profile="policy_meeting")

    def verdict(url):
        art = {**_policy_art(), "full_text_url": url,
               "citations": [{"url": url, "query": "q"},
                             {"url": "https://www.gov.cn/", "query": "gov"}]}
        res = plan_accept.accept(rec, {"P1": art})
        hit = [c for c in res["items"][0]["criteria"] if c.get("check") == "full_text_required"]
        return hit[0]["status"]

    # 真实抓到的通稿地址（新华社甘肃分社频道页，全文可访问）
    assert verdict("http://gs.news.cn/zuzhibu/20261208/cc237af753514104b43eefbb3734f586/c.html") == "PASS"
    assert verdict("https://www.gov.cn/yaowen/liebiao/202612/content_7001.htm") == "PASS"
    assert verdict("https://fakegov.cn.evil.com/a.html") == "FAIL"
    assert verdict("https://news.cn.evil.io/a.html") == "FAIL"
    assert verdict("https://baijiahao.baidu.com/s?id=1") == "FAIL"
    assert verdict("") == "UNJUDGEABLE"


def test_domain_tier_ignores_lookalike():
    assert news_checks._domain_tier("https://reuters.com.evil.io/x") == 3
    assert news_checks._domain_tier("https://gs.news.cn/a.html") == 2
    assert news_checks._domain_tier("https://www.gov.cn/a.html") == 1