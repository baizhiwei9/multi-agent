"""第二版探索引擎的增量能力：重复测量 / Pareto 前沿 / 互斥冲突 / 收口闸门。"""
import pytest

from multi_agent.frameworks import closure, contract, hypothesis
from multi_agent.projects.researcher import exploration as EX


def test_repeat_measures_and_records_spread():
    """同一配置跑两遍取均值：单次 5 和 9 → 均值 7，标准差 2，评估次数记 2。"""
    seq = [5.0, 9.0]

    def expand(spec, k, node):
        return [{"x": 1}] if not spec else []

    def evaluate(spec):
        return {"ok": True, "score": seq.pop(0)}

    out = EX.search(expand, evaluate, settings={"enabled": True, "repeat": 2, "max_evals": 2})
    best = out["best"]
    assert best["score"] == 7.0
    node = [n for n in out["nodes"] if n["id"] == best["id"]][0]
    assert node["score_std"] == 2.0 and node["evaluations"] == 2


def test_pareto_keeps_non_dominated_pairs():
    """高收益高回撤 与 低收益低回撤 互不支配 → 都要留在前沿里。"""
    specs = {
        "aggressive": {"ret": 60.0, "mdd": -0.25},
        "defensive": {"ret": 30.0, "mdd": -0.10},
        "worse": {"ret": 20.0, "mdd": -0.30},
    }
    queue = list(specs)

    def expand(spec, k, node):
        return [{"k": s} for s in queue]

    def evaluate(spec):
        obj = specs[spec["k"]]
        return {"ok": True, "score": obj["ret"], "objectives": dict(obj)}

    out = EX.search(expand, evaluate, settings={"enabled": True, "breadth": 3, "max_evals": 4})
    names = {p["spec"]["k"] for p in out["pareto"]}
    assert names == {"aggressive", "defensive"}


def test_mutually_exclusive_hypotheses_conflict():
    a = hypothesis.make("动量能提收益", "跑 2025 回测算年化", "年化 < 10% 则否证")
    b = hypothesis.make("动量不能提收益", "跑 2025 回测算年化", "年化 > 10% 则否证",
                        contradicts="动量能提收益")
    a = hypothesis.resolve(a, "supported", evidence="2025 年化 45.8%")
    b = hypothesis.resolve(b, "supported", evidence="2025 年化 45.8%")
    k = hypothesis.knowledge([a, b])
    assert k["verdict"] == "conflict" and len(k["conflicts"]) == 1


def test_closure_blocks_no_knowledge():
    c = contract.build(goal="有没有能把 2025 收益做高的配置", deliverable="配置与指标表",
                       non_goals=["不加杠杆"], acceptance=["2025 收益 ≥ 40%"])
    h = hypothesis.make("动量能提收益", "跑 2025 回测算年化", "年化 < 10% 则否证")
    verdict = closure.check(c, [h])
    assert not verdict["ok"] and "没有产生知识" in " ".join(verdict["reasons"])
    with pytest.raises(closure.ClosureError):
        closure.gate(c, [h])


def test_closure_passes_when_answered():
    c = contract.build(goal="有没有能把 2025 收益做高的配置", deliverable="配置与指标表",
                       non_goals=["不加杠杆"], acceptance=["2025 收益 ≥ 40%"])
    h = hypothesis.make("动量能提收益", "跑 2025 回测算年化", "年化 < 10% 则否证")
    h = hypothesis.resolve(h, "refuted", evidence="年化 3.1% < 10%")
    assert closure.gate(c, [h])["knowledge"]["verdict"] == "answered_question"

def test_repeat_cannot_exceed_max_evals_hard_cap():
    """repeat 是一次评估的真实成本，不能把 max_evals 硬上限冲穿。"""
    calls = {"n": 0}

    def expand(spec, k, node):
        return [{"x": spec or 1}, {"x": 2}] if spec is None else []

    def evaluate(spec):
        calls["n"] += 1
        return {"ok": True, "score": 1.0}

    out = EX.search(expand, evaluate, settings={
        "enabled": True, "repeat": 3, "max_evals": 4, "breadth": 2, "depth": 2,
    })
    assert out["stats"]["evaluations"] <= 4
    assert calls["n"] == out["stats"]["evaluations"]
    assert out["stats"]["stopped"] == "budget"
