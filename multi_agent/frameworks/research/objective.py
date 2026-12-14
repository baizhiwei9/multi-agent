"""目标契约：先锁"要解决什么"，再允许任何领域动作。

为什么需要它
------------
"探索一下"这类请求最容易被编译成"把眼前那个东西做一遍"：
用户要的是**能力/机制**上的推进，Agent 却去做**某个具体策略**的优化。
一旦第一轮锚定错，后面越努力越偏——这不是偷懒，是**目标漂移**。

三道闸
------
1. ``ObjectiveContract``：把原始请求拆成 goal / non_goals / deliverable /
   success_criteria，并要求至少 2 种解读（防锚定）。
2. ``check_plan``：计划的目标、步骤、交付物必须能对回 goal；只执行不提问 → 拒。
3. ``check_artifact``：产物必须落在 goal 允许的范围内，否则 scope drift。

纯 stdlib，0 token；判定只做字符串/结构匹配，不猜语义。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class ObjectiveContract:
    ask: str                                  # 用户原话
    goal: str = ""                            # 复述后的目标（必须非空）
    non_goals: List[str] = field(default_factory=list)
    deliverable: str = ""                     # 交付物：知识/机制/代码，不是"某策略报告"
    success_criteria: List[str] = field(default_factory=list)
    alternatives: List[Dict[str, str]] = field(default_factory=list)
    # alternatives: [{"reading": "...", "why": "..."}]，至少 2 条
    chosen: str = ""                          # 选中的解读
    allowed_domains: List[str] = field(default_factory=list)  # 允许出现的领域词

    def filled(self) -> bool:
        return bool(self.goal.strip() and self.deliverable.strip()
                    and self.success_criteria and len(self.alternatives) >= 2)


def _hits(text: str, words: Sequence[str]) -> List[str]:
    t = str(text or "")
    return [w for w in words if w and w in t]


def check_plan(contract: ObjectiveContract, plan: Dict[str, Any]) -> Dict[str, Any]:
    """计划级检查：目标是否被复述、是否锚定、是否只执行不探索、是否漂移。"""
    findings: List[Dict[str, Any]] = []

    def add(code: str, message: str, severity: str = "error") -> None:
        findings.append({"code": code, "severity": severity, "message": message})

    if not contract.filled():
        add("contract_incomplete",
            "目标契约缺 goal/deliverable/success_criteria，或解读少于 2 种（锚定风险）")
    if not contract.goal:
        add("goal_not_restated", "没有把用户原话复述成可验收的 goal")

    steps = plan.get("steps") or []
    kinds = {str(s.get("kind") or s.get("type") or "") for s in steps}
    has_hypothesis = any(k in ("hypothesis", "diverge", "probe", "test") for k in kinds)
    has_kill = any(k in ("kill", "falsify", "ablate") for k in kinds)
    if steps and not has_hypothesis:
        add("execution_only", "计划只有执行步骤，没有假设/试验/证伪步骤——这不是探索")
    if steps and not has_kill:
        add("no_falsification", "没有定义'什么结果算失败'，无法证伪", "warn")

    target = str(plan.get("target") or "")
    if target and contract.allowed_domains:
        if not _hits(target, contract.allowed_domains):
            add("objective_drift",
                f"计划目标 {target!r} 不在允许域 {contract.allowed_domains}：做的是别的任务")

    deliverable = str(plan.get("deliverable") or "")
    if deliverable and contract.deliverable:
        # 交付物类型必须同族：机制/知识 vs 某个标的的报告
        if ("报告" in deliverable and "报告" not in contract.deliverable
                and "机制" in contract.deliverable):
            add("deliverable_mismatch",
                f"要的是 {contract.deliverable!r}，计划交付 {deliverable!r}")

    return {"ok": not any(f["severity"] == "error" for f in findings),
            "findings": findings}


def check_artifact(contract: ObjectiveContract, artifact: Dict[str, Any]) -> Dict[str, Any]:
    """产物级检查：这个产物在回答 goal 吗，还是在做某个 domain 的活。"""
    findings: List[Dict[str, Any]] = []
    label = str(artifact.get("label") or artifact.get("path") or "")
    if contract.allowed_domains and label:
        if not _hits(label, contract.allowed_domains):
            findings.append({
                "code": "artifact_out_of_scope", "severity": "error",
                "message": f"产物 {label!r} 不在允许域 {contract.allowed_domains}"})
    if artifact.get("is_knowledge") is False:
        findings.append({
            "code": "artifact_not_knowledge", "severity": "warn",
            "message": "产物是执行结果，不是新知识；探索要能回答'学到了什么'"})
    return {"ok": not any(f["severity"] == "error" for f in findings),
            "findings": findings}


def demo_contract() -> ObjectiveContract:
    """这次对话的正确契约（供 demo/测试）。"""
    return ObjectiveContract(
        ask="增强 multi-agent 框架的探索能力，看它能不能往下走、并防止偷懒",
        goal="定位探索失败的机制原因，并在 multi-agent 框架里加可执行的闸门",
        non_goals=["优化某个具体策略（TDA/ETF/行业轮动）的收益"],
        deliverable="框架机制（代码 + 测试 + 失败样例）",
        success_criteria=["同一份偷懒记录会被闸门判 fail",
                          "纪律版记录 pass", "7 轮目标升级可运行"],
        alternatives=[
            {"reading": "框架缺少目标契约与范围闸",
             "why": "探索被编译成执行，第一轮锚定后越走越偏"},
            {"reading": "框架缺少发散与证伪结构",
             "why": "只有 DAG 执行步骤，没有假设/试验/杀项"},
            {"reading": "模型早停",
             "why": "拿到第一个像样结果就交付"},
        ],
        chosen="机制原因（契约+发散+闸门），模型早停是放大因素",
        allowed_domains=["multi_agent", "frameworks", "research", "框架", "闸门", "探索"],
    )
