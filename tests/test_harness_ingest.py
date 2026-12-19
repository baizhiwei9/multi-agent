"""运行期事件 → 账本的合并规则。"""
from __future__ import annotations

import pytest

from multi_agent.harness.ingest import ledger_from_events, ledger_from_steps, policy_from_spec


def test_events_merge_dispatch_and_return():
    events = [
        {"run_id": "r1", "call_id": "t1", "parent_call_id": None, "from_role": "coordinator",
         "to_role": "planner", "action": "plan", "phase": "dispatch", "status": "running",
         "time": "2026-12-18 10:00:00", "started": "2026-12-18 10:00:00"},
        {"run_id": "r1", "call_id": "t1", "phase": "return", "status": "ok",
         "time": "2026-12-18 10:00:02", "ended": "2026-12-18 10:00:02",
         "duration_ms": 2000, "tokens": 120, "cost": 0.02},
        {"run_id": "r1", "call_id": "t2", "parent_call_id": "t1", "from_role": "planner",
         "to_role": "worker", "action": "probe", "phase": "dispatch", "status": "running",
         "time": "2026-12-18 10:00:03", "started": "2026-12-18 10:00:03"},
        {"run_id": "r1", "call_id": "t2", "phase": "return", "status": "degraded",
         "time": "2026-12-18 10:00:05", "ended": "2026-12-18 10:00:05",
         "duration_ms": 2000, "tokens": 80, "cost": 0.03},
    ]
    led = ledger_from_events(events)
    assert [e.seq for e in led.events] == [1, 2]
    assert led.events[0].tokens == 120
    assert led.events[1].parent_call_id == "t1"
    assert led.events[1].status == "degraded"
    assert led.summary()["sunk_cost"] == pytest.approx(0.03)


def test_steps_fallback_and_policy():
    steps = {
        "plan": {"state": "succeeded", "started": 0, "ended": 1},
        "work": {"state": "failed", "started": 1, "ended": 2, "cost": 0.1},
    }
    spec = {"concurrency": 2, "steps": [
        {"name": "plan", "capability": "planner", "action": "plan", "depends_on": []},
        {"name": "work", "capability": "worker", "action": "probe",
         "depends_on": ["plan"], "max_retries": 2},
    ]}
    led = ledger_from_steps(steps, spec)
    assert led.events[0].to_role == "planner"
    assert led.events[1].parent_call_id == "plan"
    assert led.events[1].status == "failed"
    assert policy_from_spec(spec).max_calls == 4      # (1) + (1+2)
    assert policy_from_spec(spec).max_width == 2