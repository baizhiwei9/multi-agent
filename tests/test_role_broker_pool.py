"""协调者的角色池：`--role` 在协调者模式下只当「这局能领哪些角色」。"""
from __future__ import annotations

import pytest

from multi_agent.role_broker import RoleBroker

AGENTS = [{"roles": [
    {"name": "bull_policy", "actions": ["argue"]},
    {"name": "bear_valuation", "actions": ["argue"]},
    {"name": "supervisor", "actions": ["argue", "verdict"]},
    {"name": "report", "actions": ["build"]},
]}]


def _broker(tmp_path, owner, allow=None):
    return RoleBroker(lambda *a, **k: {"state": "succeeded", "result": {"text": "x"}},
                      lambda: AGENTS, owner=owner, db_path=str(tmp_path / "b.db"),
                      allow=allow)


def test_pool_limits_roster(tmp_path):
    b = _broker(tmp_path, "a", allow=["bull_policy", "supervisor"])
    caps = [r["capability"] for r in b.roster({})["roles"]]
    assert caps == ["bull_policy", "supervisor"]
    assert b.roster({})["free"] == ["bull_policy", "supervisor"]


def test_pool_rejects_roles_outside_it(tmp_path):
    b = _broker(tmp_path, "a", allow=["bull_policy"])
    with pytest.raises(ValueError):
        b.claim({"capability": "report"})
    assert b.claim({})["capability"] == "bull_policy"


def test_pool_exhausted_reports_clearly(tmp_path):
    a = _broker(tmp_path, "a", allow=["bull_policy"])
    a.claim({})
    b = _broker(tmp_path, "b", allow=["bull_policy"])
    with pytest.raises(ValueError):
        b.claim({})