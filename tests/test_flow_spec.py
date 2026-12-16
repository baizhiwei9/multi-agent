"""spec/flow.json 骨架与漂移校验的回归测试（不联网、不画图）。"""
from __future__ import annotations

from types import SimpleNamespace

from multi_agent.observability.flow_spec import (check_trace, default_spec_path,
                                                 load_spec, validate_spec)


def _trace(pairs, actors=None):
    msgs = [SimpleNamespace(src=s, dst=d) for s, d in pairs]
    actors = actors if actors is not None else sorted({x for p in pairs for x in p})
    return SimpleNamespace(actors=[(a, a) for a in actors], messages=msgs)


def test_spec_file_exists_and_valid():
    assert default_spec_path().exists()
    spec = load_spec()
    assert spec["version"] == "flow-spec/1.0"
    assert validate_spec(spec) == []


def test_hard_order_is_discuss_then_supervisor_then_report():
    spec = load_spec()
    assert spec["hard_order"] == ["debate", "supervisor", "report"]
    stages = spec["stages"]
    # 硬顺序必须与阶段声明里的先后一致，不允许颠倒
    assert stages.index("debate") < stages.index("supervisor") < stages.index("report")


def test_conforming_trace_has_no_drift():
    spec = load_spec()
    tr = _trace([
        ("trade", "hub"), ("hub", "events"), ("events", "sources"),
        ("sources", "events"), ("events", "hub"), ("hub", "trade"),
    ], actors=["trade", "hub", "events", "sources"])
    drift = check_trace(tr, spec)
    assert drift["actor_undeclared"] == []
    assert drift["edge_undeclared"] == []


def test_undeclared_actor_and_edge_are_reported():
    spec = load_spec()
    tr = _trace([("trade", "ghost"), ("ghost", "hub")], actors=["trade", "hub", "ghost"])
    drift = check_trace(tr, spec)
    assert drift["actor_undeclared"] == ["ghost"]
    assert "trade→ghost" in drift["edge_undeclared"]


def test_dynamic_seat_actor_matches_wildcard():
    spec = load_spec()
    tr = _trace([("hub", "seat1"), ("seat1", "seat2"), ("seat2", "hub")],
                actors=["hub", "seat1", "seat2"])
    drift = check_trace(tr, spec)
    assert drift["actor_undeclared"] == []
    assert drift["edge_undeclared"] == []


def test_declared_but_unused_edge_is_listed():
    spec = load_spec()
    tr = _trace([("trade", "hub"), ("hub", "trade")], actors=["trade", "hub"])
    drift = check_trace(tr, spec)
    assert "events→sources" in drift["edge_unused"]


def test_validate_spec_catches_unknown_stage():
    spec = {"actors": [{"id": "a"}, {"id": "b"}], "stages": ["x"],
            "edges": [{"src": "a", "dst": "b", "label": "l", "stage": "y"}],
            "hard_order": ["x"]}
    issues = validate_spec(spec)
    assert any("未在 stages" in i for i in issues)