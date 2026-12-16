"""组合器：拿探针指标判「候选是否真的更好」，并且只认硬证据。

判定结构（与 Harness² 的组合器同构，但输出只有两种动作）
------------------------------------------------------
质量指标当**闸门**：不许下降，降了就退回。
效率指标当**触发器**：必须明显改善，否则退回。
两条都过才算 ``candidate_better``；其余一律 ``retain``（退回 H₀）。

为什么不是「加权打分」
----------------------
加权会让「收益高但回撤大」的候选靠总分取胜——分数一给，问题就只是换个数的权重。
所以这里不做加权：先看有没有可行（质量不降），再看有没有理由（效率明显改善）。

为什么阈值要留可配
------------------
0.85 步数 / 0.5 reflow 是起点不是真理。同一份 profile 跑两次本身就有波动，
阈值必须落在波动带外面，否则会判出「有效」「无效」两个结果。标定方法：
取最近 20 次同类任务的四个量，看正常波动范围再定（见 docs/HARNESS_EVOLVE.md）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .probe import ProbeResult

#: 质量指标（不许下降）
QUALITY_METRICS = ("hypothesis_survival", "evidence_coverage")
#: 效率指标（至少改善一项）
EFFICIENCY_METRICS = ("steps", "reflow")

CANDIDATE_BETTER = "candidate_better"
RETAIN = "retain"

DEFAULT_POLICY: Dict[str, Any] = {
    "quality_floor": 1.0,        # 质量 >= 基线 × floor 才算不下降
    "steps_improve": 0.85,       # 步数 <= 基线 × 0.85 算明显改善
    "reflow_improve": 0.5,       # reflow <= 基线 × 0.5 算明显改善
    "require_efficiency_trigger": True,
}


@dataclass
class Decision:
    """组合器的结论。``reasons`` 是给人看的判定路径，``metrics`` 是依据。"""

    action: str
    reasons: List[str] = field(default_factory=list)
    metrics: Dict[str, Dict[str, Optional[float]]] = field(default_factory=dict)
    evidence: List[str] = field(default_factory=list)
    policy: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_candidate_better(self) -> bool:
        return self.action == CANDIDATE_BETTER

    def to_dict(self) -> Dict[str, Any]:
        return {"action": self.action, "reasons": self.reasons,
                "metrics": self.metrics, "evidence": self.evidence,
                "policy": self.policy}


def compose(probe: ProbeResult, policy: Optional[Dict[str, Any]] = None) -> Decision:
    """按「信号足够 → 质量不降 → 效率改善」三段判，任一段不过即 retain。"""
    pol = dict(DEFAULT_POLICY)
    pol.update(policy or {})
    metrics = probe.metrics
    evidence = [t for t in (probe.baseline.trace_id, probe.candidate.trace_id) if t]

    def _retain(*reasons: str) -> Decision:
        return Decision(action=RETAIN, reasons=list(reasons), metrics=metrics,
                        evidence=evidence, policy=pol)

    # 1) 信号是否足够：比率类指标任一侧为 None 就没法比
    for name in QUALITY_METRICS:
        row = metrics.get(name) or {}
        if row.get("baseline") is None or row.get("candidate") is None:
            return _retain(f"insufficient_signal:{name}")
        if float(row["baseline"]) <= 0.0:
            return _retain(f"baseline_zero:{name}")

    # 2) 质量闸门：不许下降
    floor = float(pol["quality_floor"])
    for name in QUALITY_METRICS:
        row = metrics[name]
        base, cand = float(row["baseline"]), float(row["candidate"])
        if cand + 1e-9 < base * floor:
            return _retain(f"quality_drop:{name}({base:.3f}->{cand:.3f})")

    # 3) 效率触发器：至少一项明显改善
    triggers: List[str] = []
    for name in EFFICIENCY_METRICS:
        row = metrics.get(name) or {}
        if row.get("baseline") is None or row.get("candidate") is None:
            continue
        base, cand = float(row["baseline"]), float(row["candidate"])
        if base <= 0:
            continue
        ratio_key = "steps_improve" if name == "steps" else "reflow_improve"
        if cand <= base * float(pol[ratio_key]):
            triggers.append(f"{name}:{base:.0f}->{cand:.0f}")
    if not triggers and pol.get("require_efficiency_trigger", True):
        return _retain("no_efficiency_gain")

    reasons = ["quality_held:" + ",".join(
        f"{n}({metrics[n]['baseline']:.3f}->{metrics[n]['candidate']:.3f})"
        for n in QUALITY_METRICS)]
    if triggers:
        reasons.append("efficiency_gain:" + ",".join(triggers))
    else:
        reasons.append("efficiency_trigger_disabled")
    return Decision(action=CANDIDATE_BETTER, reasons=reasons, metrics=metrics,
                    evidence=evidence, policy=pol)