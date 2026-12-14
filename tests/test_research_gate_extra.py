import pytest
from multi_agent.frameworks.research import RunRecord
from multi_agent.frameworks.research.gate import check

def test_gate_raises_on_lazy():
    rec = RunRecord(target="x", source={"pulled": False},
                    claims=[{"text": "10%", "numeric": True, "evidence": []}])
    with pytest.raises(AssertionError):
        check({"record": rec.to_dict()})

def test_gate_passes_disciplined():
    rec = RunRecord(target="x",
                    source={"pulled": True, "commit": "abc", "ran_original": True},
                    claims=[{"text": "10%", "numeric": True, "evidence": ["a.csv"], "verified": True}],
                    attempts=[], rounds=[{"new_question": "q", "evidence": ["e"]}]*3,
                    cost_model=True)
    rep = check({"record": rec.to_dict(), "min_rounds": 3})
    assert rep["verdict"] == "pass"
