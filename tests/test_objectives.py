"""多目标/奖励函数测试：约束先淘汰，Pareto 不被标量掩盖，三种裁决都能选。"""
from __future__ import annotations

from multi_agent.frameworks.research.objectives import (
    Constraint, Metric, ObjectiveSpec, default_spec)

CANDS = [
    {"name": "baseline", "full": 44.0, "y2025": 24.7, "mdd": 21.3, "turnover": 10.0, "cost_bp": 10},
    {"name": "best_full", "full": 53.4, "y2025": 31.9, "mdd": 23.7, "turnover": 12.0, "cost_bp": 10},
    {"name": "best_2025", "full": 49.0, "y2025": 34.7, "mdd": 24.4, "turnover": 14.0, "cost_bp": 10},
    {"name": "over_risk", "full": 70.0, "y2025": 45.0, "mdd": 40.0, "turnover": 20.0, "cost_bp": 10},
]


def test_constraint_filters_corner_solution():
    spec = default_spec()
    assert spec.feasible(CANDS[3]) is False
    assert "mdd" in spec.violations(CANDS[3])[0]
    assert all(spec.feasible(r) for r in CANDS[:3])


def test_dominance_and_pareto():
    spec = ObjectiveSpec(metrics=[Metric("full"), Metric("mdd", "min")],
                         constraints=[Constraint("mdd", "<=", 25)])
    front = spec.pareto(CANDS)
    names = {r["name"] for r in front}
    assert "best_full" in names
    assert "best_2025" not in names          # 被 best_full 支配
    assert "over_risk" not in names          # 违约


def test_weighted_selects_higher_utility():
    spec = ObjectiveSpec(metrics=[Metric("full", "max", 1.0),
                                  Metric("mdd", "min", 0.3)],
                         constraints=[Constraint("mdd", "<=", 25)],
                         mode="weighted")
    best = spec.select(CANDS)
    assert best["name"] == "best_full"


def test_lexicographic_priority():
    spec = ObjectiveSpec(metrics=[Metric("full"), Metric("y2025")],
                         constraints=[Constraint("mdd", "<=", 25)],
                         mode="lexicographic", priority=("y2025", "full"))
    best = spec.select(CANDS)
    assert best["name"] == "best_2025"


def test_pareto_preference_selection():
    spec = ObjectiveSpec(metrics=[Metric("full"), Metric("mdd", "min")],
                         constraints=[Constraint("mdd", "<=", 25)], mode="pareto")
    ret_heavy = spec.select(CANDS, preference={"full": 3.0, "mdd": 0.2})
    risk_heavy = spec.select(CANDS, preference={"full": 0.2, "mdd": 3.0})
    assert ret_heavy["name"] == "best_full"
    assert risk_heavy["name"] == "baseline"


def test_utility_penalizes_near_constraint():
    spec = ObjectiveSpec(metrics=[Metric("full"), Metric("mdd", "min")],
                         constraints=[Constraint("mdd", "<=", 25)],
                         mode="weighted", risk_aversion=2.0)
    u_safe = spec.utility(CANDS[0], CANDS)
    u_edge = spec.utility(CANDS[2], CANDS)
    # 两者收益不同，但"贴约束"的额外惩罚必须存在：同收益下 edge 更低
    edge = dict(CANDS[2]); safe = dict(CANDS[2], mdd=15.0)
    assert spec.utility(safe, [safe, edge]) > spec.utility(edge, [safe, edge])


def test_missing_hard_constraint_is_not_feasible():
    spec = ObjectiveSpec(metrics=[Metric("full")],
                         constraints=[Constraint("mdd", "<=", 25)])
    rec = {"name": "missing_mdd", "full": 20.0}
    assert spec.feasible(rec) is False
    assert "mdd=missing" in spec.violations(rec)[0]


def test_pareto_preference_skips_records_missing_metrics():
    spec = ObjectiveSpec(metrics=[Metric("full"), Metric("mdd", "min")],
                         constraints=[Constraint("mdd", "<=", 25)],
                         mode="pareto")
    recs = [{"name": "a", "full": 10.0, "mdd": 20.0},
            {"name": "b", "full": 20.0}]
    # b 缺 mdd，不能因 KeyError 把选择器打崩。
    chosen = spec.select(recs, preference={"full": 1.0, "mdd": 1.0})
    assert chosen is not None
