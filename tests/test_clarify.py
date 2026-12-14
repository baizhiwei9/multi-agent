import pytest
from multi_agent.frameworks.research.clarify import ClarifyGate, NeedUserInput

def test_original_request_needs_user():
    g = ClarifyGate()
    rep = g.inspect("探索行业标准态流形因子映射，看看能不能优化提高")
    assert rep["status"] == "need_user"
    ids = {q["id"] for q in rep["questions"]}
    assert {"target", "metric", "period"} <= ids

def test_explicit_request_passes():
    g = ClarifyGate()
    rep = g.inspect("对 industry_rotation_dynamic 做优化，目标 2025 收益，区间 2025，成本 10bp，MDD 25%")
    assert rep["status"] == "ok", rep

def test_require_raises_with_questions():
    g = ClarifyGate()
    with pytest.raises(NeedUserInput) as ei:
        g.require("优化一下")
    assert ei.value.questions

def test_answers_can_fill_slots():
    g = ClarifyGate()
    g.answers.update({"target": "industry_rotation_dynamic", "metric": "y2025", "period": "2025"})
    rep = g.inspect("优化")
    assert rep["status"] == "ok", rep
