"""角色协调者：DSH sub agent 先领角色，再以该角色发言。"""
from __future__ import annotations

import pytest

from multi_agent.role_broker import RoleBroker

AGENTS = [{"roles": [
    {"name": "bull_policy", "actions": ["argue"], "description": "正方"},
    {"name": "bear_valuation", "actions": ["argue"], "description": "反方"},
    {"name": "supervisor", "actions": ["argue", "verdict"], "description": "经理"},
]}]


def _submit_ok(cap, action, params, timeout):
    return {"state": "succeeded",
            "result": {"text": f"{cap} 发言：{params.get('topic')}", "stance": "BULL"}}


def _broker(tmp_path, owner, submit=None):
    return RoleBroker(submit or _submit_ok, lambda: AGENTS, owner=owner,
                      db_path=str(tmp_path / "broker.db"))


def test_claim_without_capability_assigns_a_free_one(tmp_path):
    b = _broker(tmp_path, "a")
    got = b.claim({})
    assert got["capability"] == "bear_valuation"          # 按名字排序取第一个空闲
    assert b.roster({})["claimed"] == ["bear_valuation"]


def test_claim_is_exclusive_across_owners(tmp_path):
    a = _broker(tmp_path, "a")
    a.claim({"capability": "bull_policy"})
    b = _broker(tmp_path, "b")
    with pytest.raises(ValueError):
        b.claim({"capability": "bull_policy"})
    assert b.claim({})["capability"] == "bear_valuation"


def test_claim_unknown_role_lists_available(tmp_path):
    with pytest.raises(ValueError) as exc:
        _broker(tmp_path, "a").claim({"capability": "no_such_role"})
    assert "bull_policy" in str(exc.value)


def test_all_roles_claimed_raises(tmp_path):
    b = _broker(tmp_path, "a")
    for _ in range(3):
        b.claim({})
    with pytest.raises(ValueError):
        b.claim({})


def test_speak_uses_claimed_role_and_posts_to_table(tmp_path):
    calls = []

    def submit(cap, action, params, timeout):
        calls.append((cap, action, params.get("topic")))
        return {"state": "succeeded",
                "result": {"text": "结论：BULL\n证据：MA40=135.542（2026-11-27）",
                           "stance": "BULL"}}

    b = _broker(tmp_path, "a", submit)
    b.claim({"capability": "supervisor"})
    out = b.speak({"topic": "今日债市"})
    assert out["capability"] == "supervisor" and out["seq"] == 1
    assert out["stance"] == "BULL"
    assert calls == [("supervisor", "argue", "今日债市")]   # verdict 不作为发言动作
    got = b.read({"topic": "今日债市"})
    assert [i["role"] for i in got["items"]] == ["supervisor"]


def test_speak_requires_claim(tmp_path):
    with pytest.raises(ValueError):
        _broker(tmp_path, "a").speak({"topic": "t"})


def test_speak_requires_topic(tmp_path):
    b = _broker(tmp_path, "a")
    b.claim({"capability": "bull_policy"})
    with pytest.raises(ValueError):
        b.speak({})


def test_speak_reports_failure_without_writing(tmp_path):
    def submit(cap, action, params, timeout):
        return {"state": "failed", "error": {"code": "handler_error", "message": "模型未配置"}}

    b = _broker(tmp_path, "a", submit)
    b.claim({"capability": "bull_policy"})
    with pytest.raises(RuntimeError):
        b.speak({"topic": "t"})
    assert b.read({"topic": "t"})["items"] == []


def test_state_lists_pending(tmp_path):
    b = _broker(tmp_path, "a")
    b.claim({"capability": "bull_policy"})
    b.speak({"topic": "t"})
    st = b.state({"topic": "t", "roles": ["bull_policy", "supervisor"]})
    assert st["spoken"] == ["bull_policy"]
    assert st["next"] == "supervisor"


def test_release_frees_the_seat(tmp_path):
    a = _broker(tmp_path, "a")
    a.claim({"capability": "bull_policy"})
    assert a.release({})["released"] == ["bull_policy"]
    b = _broker(tmp_path, "b")
    assert b.claim({"capability": "bull_policy"})["capability"] == "bull_policy"