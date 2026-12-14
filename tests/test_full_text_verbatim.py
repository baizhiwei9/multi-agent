"""正文逐句核对（full_text_verbatim）与取文规范（fulltext）的测试。

样本用真实页面（`tests/fixtures/gov_meeting_1207.html`，新华社甘肃分社频道页），
这些用例全部离线；联网取文只在 test_fetch_refuses_* 里被拒绝路径覆盖。
"""
from __future__ import annotations

import pathlib

import pytest

from multi_agent.frameworks.news import fulltext as ft   # 取文与比对归新闻框架
from multi_agent.integrations import plan_accept, plan_audit

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "gov_meeting_1207.html"
URL = "http://gs.news.cn/zuzhibu/20261208/cc237af753514104b43eefbb3734f586/c.html"


@pytest.fixture(scope="module")
def page():
    raw = ft._decode(FIXTURE.read_bytes())
    return {"raw": raw, "stripped": ft.strip_html(raw)}


@pytest.fixture(scope="module")
def body(page):
    return ft.extract_main_text(page["stripped"])


def test_strip_html_drops_script_and_comments(page):
    stripped = page["stripped"]
    assert "<script" not in stripped and "</div>" not in stripped
    assert "function(" not in stripped and "var " not in stripped
    # token 预算：清洗后至少砍掉 65%（原始页面里大半是脚本与标签）
    assert len(stripped) < len(page["raw"]) * 0.35


def test_extract_main_text_bounds(page, body):
    assert body.startswith("新华社北京12月7日电")
    assert "会议还研究了其他事项" in body
    # 页脚噪声必须被切掉，不能跟着正文一起去比对
    for noise in ("版权所有", "ICP备", "All Rights Reserved", "主办"):
        assert noise not in body
    assert len(body) < 2000


def test_match_ratio_levels(body):
    assert ft.match_ratio("分析研究2027年经济工作", body) == 1.0
    touched = ft.match_ratio("分析研判2027年经济工作", body)
    assert 0.8 <= touched < 1.0, touched
    unrelated = ft.match_ratio("重点讨论半导体设备国产化率提升路径", body)
    assert unrelated < 0.5, unrelated


def test_compare_facts_requires_quote(body):
    res = ft.compare_facts([{"id": "n1", "text": "会议分析研究了明年经济工作"}], body)
    assert res["no_quote"] and res["checked"] == 0


def _contract():
    return plan_audit.gate({"items": [{"task_id": "P1", "capability": "news_extract",
                                       "action": "extract", "outputs": ["facts", "inference"]}]},
                           profile="policy_meeting")


def _artifact(body, **kw):
    art = {
        "as_of": "2026-12-10", "captured_at": "2026-12-10", "event_date": "2026-12-07",
        "full_text_url": URL, "full_text_text": body, "degraded": False,
        "citations": [{"url": URL, "query": "政治局会议 通稿"},
                      {"url": "https://www.gov.cn/", "query": "中国政府网"}],
        "facts": {"n1": {"quote": "分析研究2027年经济工作", "source_level": 1},
                  "n2": {"quote": "把扩大内需战略和就业优先战略摆在突出位置", "source_level": 1}},
        "inference": ["政策连续性偏强"],
    }
    art.update(kw)
    return art


def _verbatim(rec, art):
    res = plan_accept.accept(rec, {"P1": art})
    hit = [c for c in res["items"][0]["criteria"] if c.get("check") == "full_text_verbatim"]
    return hit[0]["status"], hit[0]["evidence"]


def test_verbatim_four_states(body):
    rec = _contract()
    assert "full_text_verbatim" in {c.get("check") for c in rec["contract"]["items"][0]["criteria"]}

    status, ev = _verbatim(rec, _artifact(body))
    assert status == "PASS", ev
    assert ev["matched"] == 2 and ev["coverage"] == 1.0

    no_body = _artifact(body)
    no_body.pop("full_text_text")
    status, ev = _verbatim(rec, no_body)
    assert status == "UNJUDGEABLE" and ev["missing"] == ["full_text_text"]

    no_quote = _artifact(body, facts={"n1": {"text": "会议分析研究了明年经济工作"}})
    status, ev = _verbatim(rec, no_quote)
    assert status == "UNJUDGEABLE" and ev["no_quote"]

    tampered = _artifact(body, facts={"n1": {"quote": "把房地产税立法列为明年重点任务",
                                            "source_level": 1}})
    status, ev = _verbatim(rec, tampered)
    assert status == "FAIL" and ev["missed"]


def test_evidence_is_clipped_not_full_text(body):
    """不命中证据只回片段，避免把正文塞回上下文（省 token）。"""
    rec = _contract()
    long_quote = "这是一个明显不在通稿里出现的长句子" * 4
    status, ev = _verbatim(rec, _artifact(body, facts={"n1": {"quote": long_quote}}))
    assert status == "FAIL"
    assert len(ev["missed"][0]["quote"]) <= 40
    assert "full_text_text" not in ev


def test_fetch_refuses_bad_targets():
    for bad in ("file:///etc/passwd", "https://fakegov.cn.evil.com/a.html",
                "https://baijiahao.baidu.com/s?id=1"):
        with pytest.raises(ValueError):
            ft.fetch_official_text(bad)


def test_domain_table_single_source():
    """官方域表与 host 工具只有一处定义，避免两套白名单漂移。"""
    from multi_agent.integrations.plan_check_base import host_in_domains, url_host

    assert ft.OFFICIAL_DOMAINS == ("gov.cn", "news.cn", "xinhuanet.com", "people.com.cn")
    assert ft.host_in_domains is host_in_domains
    assert ft.url_host is url_host