"""目标契约 / 假设证伪 / 成功定义：三层的回归测试。

对应要防的三类失败：
1. 第一个被点名的对象变成目标（TDA → 目标）；
2. 计划只有执行步骤，没有"假设→试验→证伪"；
3. 只看 step succeeded，不看有没有回答原问题。
"""
import pytest

from multi_agent.frameworks import contract, hypothesis
from multi_agent.projects.researcher import exploration as EX


# ---------- 1. 目标契约 ----------

def test_object_name_is_not_a_goal():
    """「TDA」这种对象名不能当目标——必须问它要回答什么问题。"""
    r = contract.build("看一下 TDA 那套东西",
                       goal="TDA", deliverable="机制补丁", non_goals=["不改业务角色"],
                       acceptance=["1 个模块", "pytest 全绿"])
    assert not r["ok"]
    assert any(n["key"] == "goal_anchor" for n in r["needs"])
    assert "要回答什么问题" in contract.format_needs(r)


def test_mechanism_goal_rejects_execution_artifact_as_deliverable():
    """目标是"有没有 X 机制"，交付物写成"某标的的收益报告"→ 不同型，必须挡住。"""
    r = contract.build(goal="框架有没有 MCTS 式探索机制",
                       deliverable="TDA 策略收益报告",
                       non_goals=["不做新策略"], acceptance=["新增 1 个模块"])
    assert not r["ok"]
    assert any(n["key"] == "deliverable_mismatch" for n in r["needs"])


def test_uncheckable_acceptance_is_rejected():
    r = contract.build(goal="框架有没有 MCTS 式探索机制", deliverable="机制补丁",
                       non_goals=["不改主干"], acceptance=["效果要好"])
    assert not r["ok"]
    assert any(n["key"].startswith("acceptance[") for n in r["needs"])


def test_empty_non_goals_is_rejected_when_strict():
    r = contract.build(goal="框架有没有 MCTS 式探索机制", deliverable="机制补丁",
                       acceptance=["新增 1 个模块"])
    assert not r["ok"]
    assert any(n["key"] == "non_goals" for n in r["needs"])
    loose = contract.build(goal="框架有没有 MCTS 式探索机制", deliverable="机制补丁",
                           acceptance=["新增 1 个模块"], strict=False)
    assert loose["ok"] and loose["warnings"]


def test_contract_passes_when_all_four_present():
    r = contract.build(goal="框架有没有 MCTS 式探索机制",
                       deliverable="机制补丁 + 测试",
                       non_goals=["不改业务角色", "不接真盘"],
                       acceptance=["新增 1 个模块", "pytest 全绿", "收益回撤 ≤ 10%"])
    assert r["ok"] and r["contract"]["kind"] in ("question", "mechanism")
    assert r["contract"]["non_goals"] and r["contract"]["acceptance"]


# ---------- 2. 假设 → 试验 → 证伪 ----------

def test_hypothesis_without_falsification_is_invalid():
    with pytest.raises(hypothesis.HypothesisError):
        hypothesis.make("动量能提高 2025 收益", "跑 2025 回测算年化", "")


def test_hypothesis_test_must_be_actionable():
    with pytest.raises(hypothesis.HypothesisError):
        hypothesis.make("动量能提高 2025 收益", "更好一点", "年化 < 10% 则否证")


def test_resolve_requires_evidence():
    h = hypothesis.make("动量能提高 2025 收益", "跑 2025 回测算年化",
                        "年化 < 10% 则否证")
    with pytest.raises(hypothesis.HypothesisError):
        hypothesis.resolve(h, "supported")
    with pytest.raises(hypothesis.HypothesisError):
        hypothesis.resolve(h, "inconclusive")


def test_verdicts_follow_closed_hypotheses():
    h = hypothesis.make("动量能提高 2025 收益", "跑 2025 回测算年化",
                        "年化 < 10% 则否证")
    assert hypothesis.knowledge([h])["verdict"] == "no_gain"
    refuted = hypothesis.resolve(h, "refuted", evidence="年化 3.1% < 10%")
    k = hypothesis.knowledge([refuted])
    assert k["answered"] and k["verdict"] == "answered_question" and k["refuted"] == 1


# ---------- 3. 成功定义 + 接线 ----------

def _eng(answered: bool):
    def expand(spec, k, node):
        return [] if spec else [{"x": 1}]

    def evaluate(spec):
        return {"ok": True, "score": 9.0, "answered": answered, "new_facts": 0}

    return expand, evaluate


def test_search_refuses_failed_contract():
    bad = contract.build(goal="TDA", deliverable="报告", non_goals=["x"],
                         acceptance=["1 个结果"])
    expand, evaluate = _eng(True)
    with pytest.raises(EX.ExploreError):
        EX.search(expand, evaluate, settings={"enabled": True}, contract=bad)


def test_success_is_answered_not_score():
    expand, evaluate = _eng(True)
    ok = EX.search(expand, evaluate, settings={"enabled": True, "max_evals": 2})
    assert ok["best"]["score"] == 9.0
    assert ok["success"]["verdict"] == "answered_question" and ok["success"]["answered"]

    expand2, evaluate2 = _eng(False)
    empty = EX.search(expand2, evaluate2, settings={"enabled": True, "max_evals": 2})
    assert empty["best"]["score"] == 9.0          # 分很高
    assert empty["success"]["verdict"] == "no_gain"  # 但没回答任何问题
    assert not empty["success"]["answered"]