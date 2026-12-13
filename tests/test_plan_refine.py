"""规划阶段的三项增强：回灌重修（refine）、计划审计（audit）、多采样选优（sample）。"""
import json
import os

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


def _good():
    return json.load(open(DRUG, encoding="utf-8"))


# ---------------------------------------------------------------- refine
def test_refine_returns_early_when_already_valid():
    out = PG.refine(_good(), lambda p, e: p)
    assert out["ok"] and out["rounds"] == 0 and len(out["history"]) == 1


def test_refine_fixes_with_error_feedback_once():
    calls = []

    def creator(prev, errors):
        calls.append(list(errors))
        return _good()                      # 第二版直接给合格图

    bad = {"nodes": [_node("a", ["b"]), _node("b", ["a"])]}   # 成环
    out = PG.refine(bad, creator, max_rounds=2)
    assert out["ok"] and out["rounds"] == 1
    assert calls and any("成环" in e for e in calls[0])       # 错误清单被回灌


def test_refine_stops_at_max_rounds():
    def creator(prev, errors):
        return {"nodes": [_node("a", ["b"]), _node("b", ["a"])]}  # 一直坏

    out = PG.refine({"nodes": [_node("a", ["b"]), _node("b", ["a"])]},
                    creator, max_rounds=2)
    assert out["ok"] is False and out["rounds"] == 2


# ---------------------------------------------------------------- audit
def test_audit_flags_duplicate_refute_condition():
    plan = {"nodes": [_node("a",
                            accept={"key": "y", "op": "gte", "value": 1},
                            refute=[{"key": "y", "op": "gte", "value": 1}])]}
    res = PG.audit(plan)
    assert res["ok"] is False
    assert any("不构成反证" in p for p in res["problems"])


def test_audit_passes_on_opposite_direction():
    plan = {"nodes": [_node("a")]}     # accept gte / refute lt 同 key 反向
    assert PG.audit(plan)["ok"]


def test_audit_flags_illegal_op():
    plan = {"nodes": [_node("a", refute=[{"key": "x", "op": "maybe", "value": 1}])]}
    res = PG.audit(plan)
    assert not res["ok"] and any("非法" in p for p in res["problems"])


# ---------------------------------------------------------------- sample
def test_sample_picks_valid_candidate():
    def creator(goal, i):
        if i < 2:
            return {"nodes": [_node("a", ["b"]), _node("b", ["a"])]}   # 坏
        return _good()

    out = PG.sample(creator, n=3, goal="g")
    assert out["ok"] and out["best"]["index"] == 2
    assert [c["ok"] for c in out["candidates"]] == [False, False, True]


def test_sample_reports_failure_when_all_bad():
    out = PG.sample(lambda g, i: {"nodes": [_node("a", ["a"])]}, n=2)
    assert out["ok"] is False and out["best"] is None


def test_sample_survives_creator_exception():
    def creator(goal, i):
        if i == 0:
            raise RuntimeError("模型超时")
        return _good()

    out = PG.sample(creator, n=2)
    assert out["ok"] and out["candidates"][0]["ok"] is False
    assert "模型超时" in out["candidates"][0]["errors"][0]


def test_score_prefers_more_parallel_and_checked():
    wide = _good()                        # 7 节点、宽度 2、都有 check（无 check 字段则 0）
    narrow = {"nodes": [_node("a"), _node("b", ["a"]), _node("c", ["b"])]}
    assert PG.score(wide) >= PG.score(narrow)