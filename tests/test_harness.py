"""Harness 账本/收尾的最小验收。"""
from __future__ import annotations

import json

import pytest

from multi_agent.harness import BudgetExceeded, Policy, StudyController


def _controller(max_calls: int = 12):
    return StudyController("测试目标", "测试对象", policy=Policy(max_calls=max_calls))


def test_order_switch_and_rollup():
    c = _controller()
    a = c.dispatch("planner", "plan")
    c.finish(a.call_id, "ok", tokens=10, cost=0.01)
    b = c.dispatch("researcher", "probe", parent=a.call_id)
    c.finish(b.call_id, "degraded", tokens=20, cost=0.02)
    d = c.switch(b.call_id, "researcher", "probe_alt", reason="口径不适用")
    c.finish(d.call_id, "ok", tokens=30, cost=0.03)

    assert [e.seq for e in c.ledger.events] == [1, 2, 3]
    assert d.switched_from == b.call_id
    assert d.transition == "switch"
    roles = {r["role"]: r for r in c.ledger.roles()}
    assert roles["researcher"]["calls"] == 2
    assert roles["researcher"]["sunk"] == pytest.approx(0.02)
    summary = c.ledger.summary()
    assert summary["total_cost"] == pytest.approx(0.06)
    assert summary["sunk_cost"] == pytest.approx(0.02)


def test_retry_keeps_call_id_and_counts_attempt():
    c = _controller()
    a = c.dispatch("worker", "probe")
    c.finish(a.call_id, "failed", cost=0.01)
    b = c.retry(a.call_id)
    c.finish(b.call_id, "ok", cost=0.02)
    assert a.call_id == b.call_id
    assert b.attempt == 2
    assert c.ledger.summary()["retries"] == 1
    assert c.ledger.summary()["sunk_cost"] == pytest.approx(0.01)


def test_budget_blocks_extra_call():
    c = _controller(max_calls=1)
    c.dispatch("a", "one")
    with pytest.raises(BudgetExceeded):
        c.dispatch("b", "two")


def test_closeout_files(tmp_path):
    c = _controller()
    a = c.dispatch("planner", "plan")
    c.finish(a.call_id, "ok", tokens=100, cost=0.01)
    res = c.closeout(str(tmp_path))
    assert (tmp_path / "closeout.json").exists()
    assert (tmp_path / "closeout.md").exists()
    data = json.loads((tmp_path / "closeout.json").read_text(encoding="utf-8"))
    assert data["summary"]["total_calls"] == 1
    assert data["limits"]["max_calls"] == 12
    # 图依赖 Pillow/matplotlib，缺失时只记 warning，不阻断台账
    assert res["json"].endswith("closeout.json")