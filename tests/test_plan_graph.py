"""计划图（DAG + 规约）的验图规则：结构、可判定、可证伪、可复现。"""
import json
import os

import pytest

from multi_agent import plan_graph as PG

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRUG = os.path.join(HERE, "examples", "plan_graph", "drug_design.json")


def _node(nid, blocked_by=None, **kw):
    n = {"id": nid, "question": f"{nid} 是否达到阈值", "produces": nid,
         "accept": {"key": "x", "op": "gte", "value": 1},
         "refute": [{"key": "x", "op": "lt", "value": 1}],
         "reproducibility": {"source": "s", "window": "w"},
         "blocked_by": blocked_by or []}
    n.update(kw)
    return n


def test_drug_design_graph_passes_and_has_parallel_wave():
    plan = json.load(open(DRUG, encoding="utf-8"))
    res = PG.validate(plan)
    assert res["ok"], res["errors"]
    # 体外与药代都只依赖 compound → 同一波并行
    assert ["in_vitro", "pk"] in res["waves"]
    assert res["parallel_width"] >= 2
    assert res["leaves"] == ["regulatory"]


def test_cycle_rejected():
    plan = {"nodes": [_node("a", ["b"]), _node("b", ["a"])]}
    res = PG.validate(plan)
    assert not res["ok"]
    assert any("成环" in e for e in res["errors"])


def test_missing_accept_rejected():
    plan = {"nodes": [_node("a", accept=None)]}
    res = PG.validate(plan)
    assert not res["ok"]
    assert any("accept" in e for e in res["errors"])


def test_vague_word_rejected():
    plan = {"nodes": [_node("a", question="基本面是否足够好，估值合理")]}
    res = PG.validate(plan)
    assert not res["ok"]
    assert any("模糊词" in e for e in res["errors"])


def test_missing_refute_rejected():
    plan = {"nodes": [_node("a", refute=[])]}
    res = PG.validate(plan)
    assert not res["ok"]
    assert any("refute" in e for e in res["errors"])


def test_missing_dependency_rejected():
    plan = {"nodes": [_node("a", ["nobody"])]}
    res = PG.validate(plan)
    assert not res["ok"]
    assert any("不存在的节点" in e for e in res["errors"])


def test_unverified_plan_is_not_converted():
    out = PG.to_pipeline({"nodes": [_node("a", ["a"])]})
    assert out["ok"] is False and out["steps"] == []


def test_verified_plan_converts_to_steps():
    plan = json.load(open(DRUG, encoding="utf-8"))
    out = PG.to_pipeline(plan)
    assert out["ok"]
    assert out["topo"][0] == "target"
    assert out["topo"][-1] == "regulatory"
    step = next(s for s in out["steps"] if s["name"] == "clinical")
    assert step["depends_on"] == ["pk", "safety"]