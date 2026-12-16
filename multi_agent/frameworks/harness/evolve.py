"""进化编排：把「参照 → 双提案 → 探针 → 裁决 → （可选）询问人」串成一个循环。

两种模式，默认是安全的那一种
--------------------------
- ``batch``（默认）：只跑探针、只出报告，**不生成待确认条目、不询问、不写经验**。
  适合跑批、CI、无人值守。
- ``interactive``：裁决通过才 ``propose``，再由 ``confirm`` 回调问人；
  回调返回假值/None/超时，一律按「不存」处理。

为什么默认 batch
----------------
交互模式会阻塞等人。把默认设成 batch，等于强制调用方显式选择"我要停下来问人"，
而不是在批量任务里意外卡死。这与框架其他地方的默认值一致：危险动作默认关闭。

H₀ 不被改动
-----------
整个循环只读 ``baseline``，候选都是 ``baseline.apply(patch)`` 出来的副本；
循环结束 baseline 仍是原对象（``test_harness_evolve.py`` 有断言）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .compose import Decision, compose
from .experience import ExperiencePool, PendingEntry, render_question
from .probe import BehaviorTrace, ProbeResult, Runner, run_probe
from .profile import HarnessProfile

MODE_BATCH = "batch"
MODE_INTERACTIVE = "interactive"

#: 编辑器契约：看（profile, 参照轨迹）→ 回字段级 patch；不想改就回空 dict
Editor = Callable[[HarnessProfile, BehaviorTrace], Dict[str, Any]]
#: 确认回调：拿到询问文案 → 回 True/False/None，或 {"approved": bool, "boundary": str}
Confirm = Callable[[str], Any]


@dataclass
class CandidateReport:
    """一个候选的完整经过：改了什么、探针怎么说、裁决是什么、有没有入池。"""

    editor: str
    profile_id: str
    patch: Dict[str, Any] = field(default_factory=dict)
    probe: Optional[ProbeResult] = None
    decision: Optional[Decision] = None
    pending_id: str = ""
    committed: bool = False
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"editor": self.editor, "profile_id": self.profile_id,
                "patch": self.patch,
                "probe": self.probe.to_dict() if self.probe else None,
                "decision": self.decision.to_dict() if self.decision else None,
                "pending_id": self.pending_id, "committed": self.committed,
                "note": self.note}


@dataclass
class EvolveReport:
    task_key: str
    baseline_id: str
    baseline_fingerprint: str
    mode: str
    reference_trace: Optional[BehaviorTrace] = None
    candidates: List[CandidateReport] = field(default_factory=list)
    asked: int = 0
    committed: int = 0
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"task_key": self.task_key, "baseline_id": self.baseline_id,
                "baseline_fingerprint": self.baseline_fingerprint, "mode": self.mode,
                "reference_trace": (self.reference_trace.to_dict()
                                    if self.reference_trace else None),
                "candidates": [c.to_dict() for c in self.candidates],
                "asked": self.asked, "committed": self.committed, "note": self.note}

    def summary(self) -> str:
        better = [c for c in self.candidates if c.decision and c.decision.is_candidate_better]
        return (f"{len(self.candidates)} 个候选，{len(better)} 个判候选更好，"
                f"询问 {self.asked} 次，入池 {self.committed} 条")


def run_evolve(*, task_key: str, baseline: HarnessProfile, task: Any, runner: Runner,
               editors: Dict[str, Editor], pool: Optional[ExperiencePool] = None,
               mode: str = MODE_BATCH, policy: Optional[Dict[str, Any]] = None,
               confirm: Optional[Confirm] = None,
               summaries: Optional[Dict[str, str]] = None) -> EvolveReport:
    """跑一轮进化。``editors`` 用字典传，键是编辑器名（invariant / domain 等）。"""
    if mode not in (MODE_BATCH, MODE_INTERACTIVE):
        raise ValueError("mode 只能是 batch / interactive")
    if mode == MODE_INTERACTIVE and (pool is None or confirm is None):
        raise ValueError("interactive 模式必须给 pool 与 confirm；否则请用 batch")

    report = EvolveReport(task_key=task_key, baseline_id=baseline.profile_id,
                          baseline_fingerprint=baseline.fingerprint(), mode=mode)

    # 1) 参照执行：H₀ 下跑一遍，只拿行为轨迹
    try:
        report.reference_trace = runner(baseline, task)
    except Exception as exc:  # runner 自身失败（任务不可运行）不中断外部流程
        report.note = f"reference_runner_failed:{exc}"
        return report

    for name, editor in editors.items():
        patch = editor(baseline, report.reference_trace) or {}
        cand = CandidateReport(editor=name, profile_id="", patch=dict(patch))
        if not patch:
            cand.note = "empty_patch"
            report.candidates.append(cand)
            continue
        try:
            candidate = baseline.apply(patch, suffix=name)
        except Exception as exc:  # 非法字段等，记下来但不中断其它候选
            cand.note = f"patch_rejected:{exc}"
            report.candidates.append(cand)
            continue
        cand.profile_id = candidate.profile_id

        # 2) 探针：同一任务，基线与候选各跑一遍
        try:
            probe = run_probe(task, baseline, candidate, runner,
                              change=baseline.diff(candidate), task_key=task_key)
        except Exception as exc:  # 候选 runner 失败也兜住，不拿部分轨迹硬判
            cand.note = f"candidate_runner_failed:{exc}"
            report.candidates.append(cand)
            continue
        # 3) 裁决：只认指标，不看模型怎么说
        decision = compose(probe, policy)
        cand.probe, cand.decision = probe, decision

        # 4) 只有「更好 + 交互模式」才摆到人面前
        if decision.is_candidate_better and mode == MODE_INTERACTIVE and pool is not None:
            pending = pool.propose(probe, decision, task_key=task_key,
                                   summary=(summaries or {}).get(name, ""))
            cand.pending_id = pending.entry_id
            report.asked += 1
            answer = _ask(confirm, pending)  # type: ignore[arg-type]
            if _approved(answer):
                boundary = ((answer or {}).get("boundary", "")
                            if isinstance(answer, dict) else "")
                if pool.commit(pending, approved=True, boundary=boundary):
                    cand.committed = True
                    report.committed += 1
            else:
                pool.discard(pending, reason="user_declined")
        elif decision.is_candidate_better:
            cand.note = "candidate_better_not_saved(batch)"
        else:
            cand.note = "retained"

        report.candidates.append(cand)

    return report


def _ask(confirm: Optional[Confirm], pending: PendingEntry) -> Any:
    """问人。回调异常、空返回一律当作「不存」，不把异常抛给上层。"""
    if confirm is None:
        return None
    try:
        return confirm(render_question(pending))
    except Exception:
        return None


def _approved(answer: Any) -> bool:
    if answer is True:
        return True
    if isinstance(answer, dict):
        return answer.get("approved") is True
    return False