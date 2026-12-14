"""研究任务的逐步完成账本：把“做没做完”从模型自述变成可核对状态。

现有部件各管一段：

- ``plan_graph`` 验证计划结构和 accept/refute/reproducibility；
- ``debate/run`` 负责多空/审计辩论的实际发言；
- ``research_gate`` 负责偷懒审计。

缺的是把三者按**步骤**串起来的账本：每一步是否拿到证据、是否经过辩论、
辩论裁决是什么、依赖是否完成、最终能不能标 passed。本模块只做状态机，
不调模型、不读业务数据，因此可以挂在任意 pipeline 上。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

STATES = ("pending", "running", "needs_evidence", "needs_judge",
          "ready", "passed", "failed", "blocked")


@dataclass
class StepSpec:
    id: str
    question: str
    acceptance: Any = None
    refute: Any = None
    reproducibility: Any = None
    depends_on: List[str] = field(default_factory=list)
    debate_required: bool = True

    def issues(self) -> List[str]:
        issues: List[str] = []
        if not str(self.question or "").strip():
            issues.append("缺 question：不知道这一步要回答什么")
        if not self.acceptance:
            issues.append("缺 acceptance：没有可判定的通过条件")
        if not self.refute:
            issues.append("缺 refute：没有可观测的证伪条件")
        if not self.reproducibility:
            issues.append("缺 reproducibility：无法复核")
        return issues

    @classmethod
    def from_plan_node(cls, node: Dict[str, Any], *, debate_required: bool = True) -> "StepSpec":
        return cls(
            id=str(node.get("id") or node.get("name") or "").strip(),
            question=str(node.get("question") or node.get("produces") or "").strip(),
            acceptance=node.get("accept"),
            refute=node.get("refute"),
            reproducibility=node.get("reproducibility"),
            depends_on=list(node.get("blocked_by") or node.get("depends_on") or []),
            debate_required=debate_required,
        )


@dataclass
class StepRecord:
    spec: StepSpec
    state: str = "pending"
    evidence: List[Any] = field(default_factory=list)
    debate: List[Dict[str, Any]] = field(default_factory=list)
    judge: Optional[Dict[str, Any]] = None
    missing: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.spec.id, "question": self.spec.question,
            "state": self.state, "evidence": list(self.evidence),
            "debate": list(self.debate), "judge": self.judge,
            "missing": list(self.missing), "error": self.error,
            "depends_on": list(self.spec.depends_on),
        }


def _evidence(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


class CompletionLedger:
    """逐步状态机：依赖 → 证据 → 辩论 → 裁决 → completed。"""

    def __init__(self, steps: Sequence[StepSpec], *,
                 require_debate: bool = True):
        self.require_debate = bool(require_debate)
        self.records: Dict[str, StepRecord] = {}
        for spec in steps:
            if not spec.id:
                raise ValueError("StepSpec.id 不能为空")
            if spec.id in self.records:
                raise ValueError(f"重复步骤 id: {spec.id}")
            self.records[spec.id] = StepRecord(spec=spec)
        unknown = {d for r in self.records.values() for d in r.spec.depends_on
                   if d not in self.records}
        if unknown:
            raise ValueError(f"依赖不存在的步骤: {sorted(unknown)}")

    def _get(self, step_id: str) -> StepRecord:
        try:
            return self.records[step_id]
        except KeyError as exc:
            raise KeyError(f"未知步骤: {step_id}") from exc

    def start(self, step_id: str) -> Dict[str, Any]:
        rec = self._get(step_id)
        missing = [d for d in rec.spec.depends_on
                   if self.records[d].state != "passed"]
        if missing:
            rec.state = "blocked"
            rec.missing = [f"依赖未完成: {d}" for d in missing]
            return rec.to_dict()
        rec.state = "running"
        rec.error = None
        return rec.to_dict()

    def add_evidence(self, step_id: str, evidence: Any) -> Dict[str, Any]:
        rec = self._get(step_id)
        if rec.state in ("failed", "passed"):
            raise ValueError(f"步骤 {step_id} 已结束，不能再加证据")
        rec.evidence.extend(_evidence(evidence))
        if rec.evidence:
            rec.state = "running"
            rec.missing = [m for m in rec.missing if not m.startswith("缺证据")]
        return rec.to_dict()

    def debate(self, step_id: str, side: str, claim: str, evidence: Any = None) -> Dict[str, Any]:
        rec = self._get(step_id)
        side = str(side or "").strip().lower()
        if side not in ("pro", "con"):
            raise ValueError("辩论 side 只能是 pro/con")
        if not str(claim or "").strip():
            raise ValueError("辩论 claim 不能为空")
        ev = _evidence(evidence)
        rec.debate.append({"side": side, "claim": claim, "evidence": ev})
        rec.state = "needs_judge"
        if not ev:
            rec.missing.append(f"{side} 方缺证据")
        return rec.to_dict()

    def judge(self, step_id: str, verdict: str, reason: str = "",
              evidence: Any = None) -> Dict[str, Any]:
        rec = self._get(step_id)
        verdict = str(verdict or "").strip().lower()
        if verdict not in ("pass", "fail", "needs_evidence"):
            raise ValueError("judge verdict 只能是 pass/fail/needs_evidence")
        rec.judge = {"verdict": verdict, "reason": reason,
                     "evidence": _evidence(evidence)}
        if verdict == "pass":
            rec.state = "ready"
        elif verdict == "fail":
            rec.state = "failed"
            rec.error = reason or "裁判判 fail"
        else:
            rec.state = "needs_evidence"
            rec.missing.append(reason or "裁判要求补证据")
        return rec.to_dict()

    def complete(self, step_id: str, *, evidence: Any = None,
                 refute_hit: bool = False) -> Dict[str, Any]:
        rec = self._get(step_id)
        if evidence is not None:
            rec.evidence.extend(_evidence(evidence))
        issues = rec.spec.issues()
        if issues:
            rec.state = "blocked"
            rec.missing = issues
            return rec.to_dict()
        missing_deps = [d for d in rec.spec.depends_on
                        if self.records[d].state != "passed"]
        if missing_deps:
            rec.state = "blocked"
            rec.missing = [f"依赖未完成: {d}" for d in missing_deps]
            return rec.to_dict()
        if not rec.evidence:
            rec.state = "needs_evidence"
            rec.missing = ["缺证据：不能只靠模型自述完成"]
            return rec.to_dict()
        if refute_hit:
            rec.state = "failed"
            rec.error = "反证条件命中，不能通过"
            return rec.to_dict()
        if self.require_debate and rec.spec.debate_required:
            sides = {d.get("side") for d in rec.debate}
            if {"pro", "con"} - sides:
                rec.state = "needs_judge"
                rec.missing = ["需要正方和反方都提交论据"]
                return rec.to_dict()
            if not rec.judge or rec.judge.get("verdict") != "pass":
                rec.state = "needs_judge"
                rec.missing = ["辩论尚未由裁判判 pass"]
                return rec.to_dict()
        rec.state = "passed"
        rec.missing = []
        return rec.to_dict()

    def summary(self) -> Dict[str, Any]:
        rows = [r.to_dict() for r in self.records.values()]
        blocked = [r["id"] for r in rows if r["state"] in ("blocked", "failed")]
        open_steps = [r["id"] for r in rows if r["state"] != "passed"]
        return {
            "ready": not open_steps,
            "total": len(rows), "passed": sum(r["state"] == "passed" for r in rows),
            "open": open_steps, "blocked": blocked, "steps": rows,
        }


__all__ = ["STATES", "StepSpec", "StepRecord", "CompletionLedger"]
