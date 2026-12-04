"""验证官单元测试：claim 抽取、排期、无日期不硬凑、裁决证伪条件入清单。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.frameworks.verification import Verifier, extract_claims  # noqa: E402

EVENTS = [
    {"date": "2027-01-28", "event": "微软(MSFT) 披露 Q4", "kind": "fact",
     "source": "nasdaq", "market": "US", "symbols": ["MSFT"],
     "verify": "查公司 IR"},
    {"date": "2026-12-11", "event": "期权到期", "kind": "inferred",
     "source": "rule", "market": "CN", "symbols": [], "verify": "查交易所"},
]


def test_extract_claims_keeps_threshold():
    text = "若四大厂合计 capex 跌破 1 万亿美元，AI 算力链的中期逻辑才算被推翻。"
    rows = extract_claims(text, "反方")
    assert rows and rows[0]["metric"] == "capex"
    assert "万亿" in rows[0]["threshold"]


def test_claim_scheduled_on_earnings_date():
    v = Verifier(today="2026-12-04", events=EVENTS)
    out = v.run([{"speaker": "反方", "text": "若 MSFT 的 capex 指引下修，这条判断就失效。"}])
    assert out["verifications"], out
    item = out["verifications"][0]
    assert item["date"] == "2027-01-28"
    assert item["kind"] == "fact"
    assert item["market"] == "US"


def test_non_earnings_event_is_not_used():
    """机制类日历（期权到期）不能被当成验证点硬挂。"""
    v = Verifier(today="2026-12-04", events=[EVENTS[1]])
    out = v.run([{"speaker": "反方", "text": "若跌破 3600 点则判断失效。"}])
    assert out["verifications"] == []
    assert out["unverified"]


def test_no_date_no_schedule():
    v = Verifier(today="2026-12-04", events=[])
    out = v.run([{"speaker": "正方", "text": "这条判断的证伪阈值是情绪修复。"}])
    assert out["verifications"] == []
    assert out["meta"]["unverified"] >= 0


def test_judge_text_gets_scheduled():
    v = Verifier(today="2026-12-04", events=EVENTS)
    out = v.run([], judge_text="证伪触发：四大云厂商 capex 合计低于 1 万亿美元。")
    assert out["verifications"]
    assert out["verifications"][0]["from_which_claim"]