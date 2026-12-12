import pytest

from multi_agent.integrations import adjudicate as adj

CLAIM = {"statement": "昨天油价下跌的主因是库存超预期累库"}


def _cause(cid, weight=1.0, **over):
    c = {
        "id": cid,
        "statement": f"{cid} 这条原因",
        "expect": [{"key": "inv_change_wow", "op": "gt", "value": 3}],
        "refute": [{"key": "inv_change_wow", "op": "lt", "value": -2}],
        "weight": weight,
        "reproducibility": {"source": "EIA 周报", "window": "2026-12-04 当周",
                            "entry": "eia_api_v2"},
        "check": {"capability": "data", "action": "fetch", "params": {"dataset": "wpsr"}},
    }
    c.update(over)
    return c


def test_plan_rejects_unfalsifiable_and_unreproducible():
    bad = [
        {"id": "c1", "statement": "x", "expect": [{"key": "a", "value": 1}]},   # 无 refute
        {"id": "c2", "statement": "y", "refute": [{"key": "a", "value": 1}]},   # 无 expect
        {"id": "c3", "statement": "z", "expect": [{"key": "a", "value": 1}],
         "refute": [{"key": "a", "value": 2}],
         "reproducibility": {"source": "s"}},                                    # 缺 window/entry
    ]
    out = adj.plan(CLAIM, bad)
    assert out["ok"] is False
    joined = " ".join(out["errors"])
    assert "refute" in joined and "expect" in joined and "window" in joined

    ok = adj.plan(CLAIM, [_cause("c1")])
    assert ok["ok"] and ok["causes"][0]["weight"] == 1.0


def test_judge_four_values():
    c = _cause("c1")
    assert adj.judge(c, {"metrics": {"inv_change_wow": 5}})["verdict"] == "SUPPORTED"
    assert adj.judge(c, {"metrics": {"inv_change_wow": -5}})["verdict"] == "REFUTED"
    assert adj.judge(c, {"metrics": {"inv_change_wow": 0}})["verdict"] == "UNDETERMINED"
    u = adj.judge(c, {"metrics": {}})
    assert u["verdict"] == "UNJUDGEABLE" and "inv_change_wow" in u["reason"]
    # 显式缺数据：不猜，直接不可裁决
    assert adj.judge(c, {"missing": ["wpsr 周报未发布"]})["verdict"] == "UNJUDGEABLE"


def test_aggregate_ranking_and_residuals():
    vs = [
        adj.judge(_cause("c1", 3.0), {"metrics": {"inv_change_wow": 5}}),   # SUPPORTED w3
        adj.judge(_cause("c2", 2.0), {"metrics": {"inv_change_wow": -5}}),  # REFUTED  w2
        adj.judge(_cause("c3", 1.0), {"metrics": {}}),                      # UNJUDGEABLE
    ]
    out = adj.aggregate(vs, CLAIM)
    # 支持 60% 但反证 40%：存在实质反证 → 存疑，不能叫"支持"
    assert out["claim_state"] == "UNDETERMINED", out
    assert out["ranked"][0]["id"] == "c1"                 # 按权重降序
    assert [r["id"] for r in out["residuals"]] == ["c3"]
    assert out["support_share"] == 0.6 and out["refute_share"] == 0.4

    # 反证过半 → 推翻
    vs2 = [adj.judge(_cause("c1", 1.0), {"metrics": {"inv_change_wow": 5}}),
           adj.judge(_cause("c2", 2.0), {"metrics": {"inv_change_wow": -5}})]
    assert adj.aggregate(vs2, CLAIM)["claim_state"] == "REFUTED"


def test_aggregate_all_supported_and_none_judged():
    sup = [adj.judge(_cause(f"c{i}"), {"metrics": {"inv_change_wow": 9}}) for i in (1, 2)]
    assert adj.aggregate(sup, CLAIM)["claim_state"] == "SUPPORTED"
    none = [adj.judge(_cause("c1"), {"metrics": {}})]
    out = adj.aggregate(none, CLAIM)
    assert out["claim_state"] == "UNJUDGEABLE" and out["residuals"]


def test_to_pipeline_shape():
    causes = [_cause("c1", 3.0), _cause("c2", 2.0), _cause("c3", 1.0)]
    spec = adj.to_pipeline(CLAIM, causes)
    names = [s["name"] for s in spec["steps"]]
    assert names == ["check_c1", "check_c2", "check_c3", "verdict", "audit"]
    assert spec["concurrency"] == 3
    verdict = next(s for s in spec["steps"] if s["name"] == "verdict")
    assert verdict["depends_on"] == ["check_c1", "check_c2", "check_c3"]
    assert verdict["params"]["evidence_by_cause"]["c2"] == "${steps.check_c2.result}"
    audit = spec["steps"][-1]
    assert audit["reflow"] == {"to": "verdict", "on": ["fail", "suspect"], "max_rounds": 1}