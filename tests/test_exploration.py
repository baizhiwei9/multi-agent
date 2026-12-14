"""通用探索引擎：默认关、提示词可开、能剪枝/扩展/回溯、与业务无关。

跑：python -m pytest tests/test_exploration.py
"""
import pytest

from multi_agent.projects.researcher import exploration as EX
from multi_agent import plan_graph as PG
from multi_agent.projects.researcher import plan_search as PS


# ---------------------------------------------------------------- 开关
def test_default_is_off():
    cfg = EX.settings()
    assert cfg["enabled"] is False
    out = EX.resolve({}, goal="随便看看")
    assert out["enabled"] is False and out["triggered_by"] is None
    assert "explore.enabled" in out["reason"]


def test_params_can_turn_it_on():
    out = EX.resolve({"explore": {"enabled": True, "max_evals": 5}})
    assert out["enabled"] and out["triggered_by"] == "params"
    assert out["settings"]["max_evals"] == 5


def test_prompt_does_not_auto_enable_by_default():
    """默认只认手动开关：提示词命中意图词也不自动开（用户明确要求）。"""
    out = EX.resolve({}, goal="研究一下这个策略是不是能更好收益")
    assert out["enabled"] is False and out["triggered_by"] is None


def test_prompt_can_turn_it_on_when_explicitly_allowed():
    out = EX.resolve({"explore": {"from_prompt": True}},
                     goal="研究一下这个策略是不是能更好收益")
    assert out["enabled"] and out["triggered_by"] == "prompt"
    assert out["trigger_words"]


def test_prompt_trigger_off_even_when_allowed_is_false():
    out = EX.resolve({"explore": {"from_prompt": False, "enabled": False}}, goal="探索一下")
    assert out["enabled"] is False


@pytest.mark.parametrize("raw", [{"max_evals": 0}, {"breadth": "3"},
                                 {"depth": True}, {"ucb_c": -1},
                                 {"explore": {"bogus": 1}}])
def test_bad_settings_raise(raw):
    with pytest.raises(EX.ExploreError):
        EX.settings(raw.get("explore", raw))


def test_unknown_key_reported():
    with pytest.raises(EX.ExploreError) as e:
        EX.settings({"brace": 9})
    assert "brace" in str(e.value)


# ---------------------------------------------------------------- 引擎
def _grid_search():
    """一个最小领域：格子 x∈0..2, y∈0..2，真值 f=x+y，只有 x=2,y=2 满分。"""
    def expand(spec, k, node):
        if spec is None:
            return [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 2, "y": 0}]
        x, y = spec["x"], spec["y"]
        return [{"x": x, "y": min(2, y + 1)}, {"x": min(2, x + 1), "y": y}]

    def evaluate(spec):
        if not isinstance(spec, dict):
            return {"ok": False, "score": 0, "reasons": ["空候选"]}
        return {"ok": True, "score": float(spec["x"] + spec["y"]),
                "reasons": []}
    return expand, evaluate


def test_search_finds_best_and_reports_stats():
    expand, evaluate = _grid_search()
    # 真值峰值 (2,2) 需要走两步扩展，所以深度给 3；深度 2 只能到 (2,1)=3 分
    out = EX.search(expand, evaluate,
                    settings={"enabled": True, "breadth": 3, "depth": 3, "max_evals": 20})
    assert out["ok"] and out["best"]["score"] == 4.0
    assert out["best"]["spec"] == {"x": 2, "y": 2}
    assert out["stats"]["evaluations"] <= 20
    assert out["stats"]["depth_reached"] >= 1
    assert len(out["best"]["path"]) >= 2          # 有回溯链，不是单个候选


def test_budget_is_hard_cap():
    expand, evaluate = _grid_search()
    out = EX.search(expand, evaluate,
                    settings={"enabled": True, "breadth": 5, "depth": 4, "max_evals": 3})
    assert out["stats"]["evaluations"] <= 3
    assert out["stats"]["stopped"] in ("budget", "exhausted")


def test_pruned_branch_is_not_expanded():
    seen = []

    def expand(spec, k, node):
        seen.append(spec)
        if spec is None:
            return [{"bad": True}, {"bad": False}]
        if spec.get("bad"):
            return [{"bad": "never"}]           # 剪掉后不该出现在 seen 里
        return [{"bad": False, "i": 1}]

    def evaluate(spec):
        if spec.get("bad") is True:
            return {"ok": False, "score": -1, "reasons": ["不可行"]}
        return {"ok": True, "score": 1, "reasons": []}

    out = EX.search(expand, evaluate,
                    settings={"enabled": True, "breadth": 2, "depth": 2, "max_evals": 8})
    assert {"bad": "never"} not in seen
    assert out["stats"]["pruned"] >= 1
    assert all(n["score"] >= 0 for n in out["nodes"] if n["ok"])


def test_prune_below_threshold():
    expand = lambda spec, k, node: ([] if spec is not None else [{"v": 1}, {"v": 5}])
    evaluate = lambda spec: {"ok": True, "score": spec["v"]}
    out = EX.search(expand, evaluate, settings={"enabled": True, "breadth": 2,
                                                "depth": 2, "max_evals": 5,
                                                "prune_below": 3})
    # v=1 低于 3 被剪，不再展开；v=5 保留
    assert out["best"]["score"] == 5.0
    assert out["stats"]["pruned"] == 1


def test_backprop_accumulates_visits():
    expand, evaluate = _grid_search()
    out = EX.search(expand, evaluate,
                    settings={"enabled": True, "breadth": 2, "depth": 1, "max_evals": 6})
    root = out["nodes"][0]
    assert root["visits"] >= 2                   # 每个孩子的评估都回传到根


def test_missing_evaluator_never_fakes():
    with pytest.raises(EX.ExploreError):
        EX.search(lambda s, k, n: [], None)


def test_evaluator_error_marks_pruned_not_crash():
    def evaluate(spec):
        raise RuntimeError("回测脚本挂了")

    out = EX.search(lambda s, k, n: ([] if s is not None else [{"a": 1}]),
                    evaluate, settings={"enabled": True, "max_evals": 2})
    assert out["ok"] is False and out["stats"]["pruned"] == 1
    assert "回测脚本挂了" in out["nodes"][1]["reasons"][0]


def test_format_tree_marks_best():
    expand, evaluate = _grid_search()
    out = EX.search(expand, evaluate,
                    settings={"enabled": True, "breadth": 2, "depth": 1, "max_evals": 5})
    text = EX.format_tree(out)
    assert "★" in text and "评估" in text


# ---------------------------------------------------------------- 计划空间
def _plan(width=1, checked=True):
    nodes = []
    for i in range(width):
        nodes.append({
            "id": f"s{i}", "question": f"子任务 {i} 是否达标", "produces": f"p{i}",
            "accept": {"key": "x", "op": "gte", "value": 1},
            "refute": [{"key": "y", "op": "lt", "value": 2}],
            "reproducibility": {"source": "s", "window": "w"},
            "blocked_by": []})
        if checked:
            nodes[-1]["check"] = "run"
    return {"goal": "g", "nodes": nodes}


def test_plan_search_prunes_bad_plans():
    """creator 交替产出合格/不合格计划：不合格的不进下一层。"""
    def creator(goal, i, parent=None):
        if i % 3 == 0:
            return {"nodes": [{"id": "x"}]}          # 缺 accept/refute → 拒收
        return _plan(width=1 if i % 2 else 2)

    out = PS.search(creator, goal="找一份能跑的计划", breadth=3, depth=2, max_evals=9)
    assert out["ok"] is True
    assert all(n["score"] is None or n["score"] >= 0 for n in out["nodes"])
    assert out["stats"]["pruned"] >= 1
    assert out["best"]["spec"]["nodes"]


def test_plan_search_accepts_two_arg_creator():
    out = PS.search(lambda goal, i: _plan(width=1 + i % 2), goal="g",
                    breadth=2, depth=1, max_evals=4)
    assert out["ok"] and out["triggered_by"] == "researcher.plan_search"


def test_plan_search_no_valid_plan_reports_false():
    out = PS.search(lambda goal, i: {"nodes": []}, goal="g",
                    breadth=2, depth=1, max_evals=3)
    assert out["ok"] is False and out["best"] is None