"""计量口径 spec/cost.json 与 cost.py 的一致性测试（不联网、不跑场景）。"""
from __future__ import annotations

from multi_agent.cost import (Counters, default_policy_path, describe_policy,
                              load_policy, policy_issues)


def test_policy_file_exists_and_clean():
    assert default_policy_path().exists()
    assert policy_issues() == []


def test_policy_counters_match_implementation_exactly():
    policy = load_policy()
    declared = {c["key"] for c in policy["counters"]}
    assert declared == set(Counters().data.keys())


def test_policy_declares_exclusions_and_token_rule():
    policy = load_policy()
    joined = " ".join(policy["excludes"])
    assert "HTTP 头" in joined and "协议头" in joined
    assert policy["token"]["rule"]
    assert "forbidden_modules" in policy["token"]


def test_pricing_stays_out_of_framework():
    policy = load_policy()
    assert policy["pricing"]["in_framework"] is False
    assert policy["pricing"]["where"]


def test_policy_drift_is_detected():
    policy = load_policy()
    broken = {**policy, "counters": [c for c in policy["counters"] if c["key"] != "http_calls"]}
    issues = policy_issues(broken)
    assert any("未声明实际计数" in i for i in issues)


def test_describe_policy_mentions_version_and_excludes():
    s = describe_policy()
    assert "cost-policy/1.0" in s
    assert "金额不在框架内折算" in s