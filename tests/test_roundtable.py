"""圆桌台账：DSH 里多个 Agent 各扮一个角色，靠这张桌子互相看见发言。"""
from __future__ import annotations

import pytest

from examples.detective_panel import roundtable as R


def _fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("PANEL_TABLE_DB", str(tmp_path / "table.db"))


def test_post_then_read_roundtrip(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    a = R.post({"topic": "t1", "role": "bull_policy",
                "text": "结论：BULL\n证据：MA40=135.542（2026-11-27）", "round": 1})
    assert a["seq"] == 1
    got = R.read({"topic": "t1"})
    assert [i["role"] for i in got["items"]] == ["bull_policy"]
    assert got["next_since"] == 1


def test_read_since_only_returns_new_speeches(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    R.post({"topic": "t1", "role": "bull_policy", "text": "先手", "round": 1})
    got = R.read({"topic": "t1"})
    R.post({"topic": "t1", "role": "bear_valuation", "text": "反驳", "round": 1})
    got2 = R.read({"topic": "t1", "since": got["next_since"]})
    assert [i["role"] for i in got2["items"]] == ["bear_valuation"]


def test_topics_are_isolated(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    R.post({"topic": "债市", "role": "bond_macro", "text": "看多", "round": 1})
    R.post({"topic": "A股", "role": "bear_valuation", "text": "看空", "round": 1})
    assert len(R.read({"topic": "债市"})["items"]) == 1
    assert len(R.read({"topic": "A股"})["items"]) == 1


def test_role_must_be_in_server_whitelist(tmp_path, monkeypatch):
    """挂 --role bull_policy 的 Agent 不能替 bear_valuation 发言。"""
    _fresh(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        R.post({"topic": "t", "role": "bear_valuation", "text": "站错队",
                "_server_roles": ["bull_policy"]})
    ok = R.post({"topic": "t", "role": "bull_policy", "text": "我可以",
                 "_server_roles": ["bull_policy"]})
    assert ok["seq"] == 1


def test_role_defaults_to_the_only_own_role(tmp_path, monkeypatch):
    """挂 `--role bull_policy --role roundtable` 时，post 不写 role 也知道是谁说的。"""
    _fresh(tmp_path, monkeypatch)
    ok = R.post({"topic": "t", "text": "我发言",
                 "_server_roles": ["bull_policy", "roundtable"]})
    assert ok["role"] == "bull_policy"
    # 两个自有角色就不猜：必须显式写，否则默认错了会冒充别人
    with pytest.raises(ValueError):
        R.post({"topic": "t", "text": "我是谁",
                "_server_roles": ["bull_policy", "supervisor", "roundtable"]})


def test_state_says_who_is_pending(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    roles = ["bull_policy", "bear_valuation", "supervisor"]
    R.post({"topic": "t", "role": "bull_policy", "text": "看多", "round": 1})
    st = R.state({"topic": "t", "roles": roles})
    assert st["round"] == 1
    assert st["spoken"] == ["bull_policy"]
    assert st["pending"] == ["bear_valuation", "supervisor"]
    assert st["next"] == "bear_valuation"


def test_topic_is_required(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        R.post({"role": "bull_policy", "text": "无议题"})