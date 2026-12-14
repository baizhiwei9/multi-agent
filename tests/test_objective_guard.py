"""目标契约测试：这次 TDA 漂移必须被 plan 闸门直接判死。"""
from __future__ import annotations

from multi_agent.frameworks.research.objective import (
    ObjectiveContract, check_artifact, check_plan, demo_contract)


def _tda_plan():
    return {
        "target": "pt-src/case/tda_spd",
        "deliverable": "TDA-SP策略优化报告",
        "steps": [{"kind": "execute", "run": "backtest_22f"},
                  {"kind": "execute", "run": "optimize_grid"}],
    }


def _framework_plan():
    return {
        "target": "multi_agent.frameworks.research",
        "deliverable": "探索闸门机制（代码+测试）",
        "steps": [{"kind": "hypothesis", "q": "框架缺少目标契约"},
                  {"kind": "test", "q": "用偷懒记录跑闸门"},
                  {"kind": "kill", "q": "若闸门不能判 fail 则方案作废"}],
    }


def test_tda_drift_is_rejected_before_any_domain_work():
    rep = check_plan(demo_contract(), _tda_plan())
    codes = {f["code"] for f in rep["findings"]}
    assert rep["ok"] is False
    assert "objective_drift" in codes
    assert "execution_only" in codes
    assert "deliverable_mismatch" in codes


def test_framework_plan_passes():
    rep = check_plan(demo_contract(), _framework_plan())
    assert rep["ok"] is True, rep


def test_contract_requires_two_readings():
    c = ObjectiveContract(ask="探索", goal="做点东西", deliverable="报告",
                          success_criteria=["跑通"], alternatives=[])
    rep = check_plan(c, _framework_plan())
    assert any(f["code"] == "contract_incomplete" for f in rep["findings"])


def test_artifact_out_of_scope():
    rep = check_artifact(demo_contract(), {"label": "tda_spd/optimize_report.md"})
    assert rep["ok"] is False
    assert rep["findings"][0]["code"] == "artifact_out_of_scope"
