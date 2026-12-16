"""探针：同一任务、两份 profile，各跑一遍，只比行为，不判结论对错。

为什么只比行为
--------------
风控研究跑完得到的结论对不对，要等业务验证；拿它当判据，进化循环就永远等不到答案。
能稳定拿到的是**过程量**：跑了几步、重跑几次、被护栏打回几次、提了多少假设、
其中多少活到验证、结论里多少条能追到数据行。

这些量不需要人判断对错，代码能算，同一输入重跑可复现。Harness² 的「探针」做的
就是这件事——把「我觉得改好了」换成「同一任务下这两条轨迹差在哪」。

两边都没有信号时不许硬判
------------------------
分母为 0（没提假设、没写 claim）时比率无定义，返回 ``None``。组合器见到 ``None``
一律判「信号不足」，不猜、不按 0 分算——这是框架一贯的纪律：判不了就失败。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .profile import HarnessProfile


@dataclass
class BehaviorTrace:
    """一次执行的行为轨迹（只留可比较的量，不留正文）。"""

    trace_id: str
    profile_id: str
    steps_executed: int = 0
    reruns: int = 0
    guard_reflows: int = 0
    hypotheses: int = 0
    hypotheses_survived: int = 0
    claims: int = 0
    claims_covered: int = 0
    artifacts: List[str] = field(default_factory=list)
    tokens: int = 0
    task_key: str = ""
    started_at: str = ""

    def __post_init__(self) -> None:
        if not self.trace_id:
            self.trace_id = f"{self.profile_id}-{time.strftime('%Y%m%d%H%M%S')}"
        self.artifacts = [str(a) for a in (self.artifacts or [])]

    @property
    def survival_rate(self) -> Optional[float]:
        """假设存活率：进入验证且未被推翻 / 提出的总数。无假设时为 None。"""
        if self.hypotheses <= 0:
            return None
        return self.hypotheses_survived / self.hypotheses

    @property
    def coverage(self) -> Optional[float]:
        """证据覆盖率：能追到数据行的结论 / 结论总数。无结论时为 None。"""
        if self.claims <= 0:
            return None
        return self.claims_covered / self.claims

    def to_dict(self) -> Dict[str, Any]:
        return {"trace_id": self.trace_id, "profile_id": self.profile_id,
                "task_key": self.task_key, "steps_executed": self.steps_executed,
                "reruns": self.reruns, "guard_reflows": self.guard_reflows,
                "hypotheses": self.hypotheses,
                "hypotheses_survived": self.hypotheses_survived,
                "claims": self.claims, "claims_covered": self.claims_covered,
                "artifacts": self.artifacts, "tokens": self.tokens,
                "survival_rate": self.survival_rate, "coverage": self.coverage,
                "started_at": self.started_at}


def _metric(base: Optional[float], cand: Optional[float]) -> Dict[str, Optional[float]]:
    change = None
    if base is not None and cand is not None:
        change = cand - base
    return {"baseline": base, "candidate": cand, "delta": change}


@dataclass
class ProbeResult:
    """一次 A/B 探针的结果；``metrics`` 是组合器唯一可读的依据。"""

    task_key: str
    baseline: BehaviorTrace
    candidate: BehaviorTrace
    change: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    metrics: Dict[str, Dict[str, Optional[float]]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"task_key": self.task_key,
                "baseline": self.baseline.to_dict(),
                "candidate": self.candidate.to_dict(),
                "change": self.change, "metrics": self.metrics}


def compare(base: BehaviorTrace, cand: BehaviorTrace) -> Dict[str, Dict[str, Optional[float]]]:
    """把两条轨迹收成指标表；比率类指标分母为 0 时保持 None。"""
    return {
        "hypothesis_survival": _metric(base.survival_rate, cand.survival_rate),
        "evidence_coverage": _metric(base.coverage, cand.coverage),
        "steps": _metric(float(base.steps_executed), float(cand.steps_executed)),
        "reflow": _metric(float(base.guard_reflows), float(cand.guard_reflows)),
        "reruns": _metric(float(base.reruns), float(cand.reruns)),
        "tokens": _metric(float(base.tokens), float(cand.tokens)),
    }


#: runner 契约：给一份 profile 和任务，跑一次，回一条轨迹
Runner = Callable[[HarnessProfile, Any], BehaviorTrace]


def run_probe(task: Any, baseline: HarnessProfile, candidate: HarnessProfile,
              runner: Runner, *, change: Optional[Dict[str, Dict[str, Any]]] = None,
              task_key: str = "") -> ProbeResult:
    """按顺序跑两边：先基线（参照），再候选。

    顺序固定，不并发——并发会引入资源竞争，让「差异」里混进与 profile 无关的噪声。
    """
    base_trace = runner(baseline, task)
    cand_trace = runner(candidate, task)
    if not cand_trace.task_key:
        cand_trace.task_key = task_key or base_trace.task_key
    if not base_trace.task_key:
        base_trace.task_key = task_key
    return ProbeResult(task_key=task_key or base_trace.task_key or cand_trace.task_key,
                       baseline=base_trace, candidate=cand_trace,
                       change=change or baseline.diff(candidate),
                       metrics=compare(base_trace, cand_trace))