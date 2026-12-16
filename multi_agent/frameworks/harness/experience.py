"""经验库：只存「探针证明更好 **且** 用户点头」的条目，别的一律不留内容。

三段分工（这是本模块的存在理由）
--------------------------------
1. **代码算**：``compose.compose()`` 拿指标判出 ``candidate_better`` / ``retain``。
   模型在这里没有发言权。
2. **模型只翻译**：把「改了什么、指标变了多少」写成一句人话交给 ``render_question``。
   禁止下判断（"建议存""很有效"）——判据不在模型手里，它看不到业务真相。
3. **用户拍板**：``propose()`` 只生成待确认条目（不落盘到正式库），
   ``commit(approved=True)`` 才写；否则 ``discard()`` 只留一条轻量痕迹。

四条硬规则
----------
- 只有 ``candidate_better`` 才能 ``propose``；``retain`` 直接丢弃，不打扰人。
- ``commit`` 必须显式 ``approved=True``：超时、无响应、CI、批量跑批，一律按不存。
- 「适用边界」由人填/改，不接受模型自拟的"适用于大多数任务"。
- 丢弃也留痕（只记 decision / 指标 / 轨迹 id，不记内容），方便日后回看。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .compose import CANDIDATE_BETTER, Decision
from .probe import ProbeResult

ENTRIES_FILE = "entries.jsonl"
DISCARDED_FILE = "discarded.jsonl"
PENDING_DIR = "pending"

#: 提示文案里禁止出现的判断词（模型只许描述事实，不许替人下结论）
JUDGE_WORDS = ("建议", "值得", "很有效", "非常有效", "应该存", "必须存",
               "强烈推荐", "肯定", "必然")


class ExperienceError(ValueError):
    """经验库的用法错误（越权提交、缺依据、文案越界等）。"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def check_wording(text: str) -> str:
    """检查模型补的摘要；命中判断词直接拒绝，不"温和提醒"。"""
    hits = [w for w in JUDGE_WORDS if w in (text or "")]
    if hits:
        raise ExperienceError("摘要不得下判断（命中: " + ", ".join(hits) + "）")
    return text or ""


@dataclass
class PendingEntry:
    """待确认条目。存在 ``pending/`` 下，``commit``/``discard`` 后删除。"""

    entry_id: str
    task_key: str
    profile_id: str
    baseline_id: str
    metrics: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    change: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    evidence: List[str] = field(default_factory=list)
    summary: str = ""
    boundary: str = ""
    created_at: str = ""

    def __post_init__(self) -> None:
        if not self.entry_id:
            self.entry_id = uuid.uuid4().hex[:12]
        if not self.created_at:
            self.created_at = _now()
        check_wording(self.summary)
        self.evidence = [str(e) for e in (self.evidence or [])]

    def to_dict(self) -> Dict[str, Any]:
        return {"entry_id": self.entry_id, "task_key": self.task_key,
                "profile_id": self.profile_id, "baseline_id": self.baseline_id,
                "metrics": self.metrics, "change": self.change,
                "evidence": self.evidence, "summary": self.summary,
                "boundary": self.boundary, "created_at": self.created_at}


def _format_metric(name: str, row: Dict[str, Any]) -> str:
    base, cand = row.get("baseline"), row.get("candidate")
    if base is None or cand is None:
        return f"{name} 不可比（信号不足）"
    if name in ("steps", "reflow", "reruns", "tokens"):
        return f"{name} {base:.0f} → {cand:.0f}"
    return f"{name} {base:.3f} → {cand:.3f}"


def render_question(pending: PendingEntry) -> str:
    """生成给人看的询问。**只陈述事实**，不含任何倾向性判断。

    事实段由模板渲染、不可改；摘要段允许模型填，但已过 ``check_wording``。
    """
    lines = ["本次任务的候选 profile 在探针上的对比（基线 → 候选）："]
    for name in ("hypothesis_survival", "evidence_coverage", "steps", "reflow"):
        row = pending.metrics.get(name) or {}
        lines.append("  - " + _format_metric(name, row))
    changed = ", ".join(sorted(pending.change)) or "（无字段变化）"
    lines.append(f"变动字段：{changed}")
    if pending.summary:
        lines.append(f"改动说明：{pending.summary}")
    lines.append(f"轨迹：{', '.join(pending.evidence) or '（无）'}")
    lines.append("是否存入经验库？（存 / 不存 / 改后存）")
    return "\n".join(lines)


class ExperiencePool:
    """经验库落盘处。默认 ``<root>/entries.jsonl``。"""

    def __init__(self, root: Any):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / PENDING_DIR).mkdir(exist_ok=True)

    # ---------- 生成待确认 ----------
    def propose(self, probe: ProbeResult, decision: Decision, *,
                task_key: str = "", summary: str = "") -> PendingEntry:
        """只在 ``candidate_better`` 时允许；否则是越权提案。"""
        if decision.action != CANDIDATE_BETTER:
            raise ExperienceError(
                f"只有 candidate_better 才能提案，当前是 {decision.action}")
        if not decision.evidence:
            raise ExperienceError("提案缺轨迹证据，不许入池")
        pending = PendingEntry(
            entry_id=uuid.uuid4().hex[:12],
            task_key=task_key or probe.task_key,
            profile_id=probe.candidate.profile_id,
            baseline_id=probe.baseline.profile_id,
            metrics=probe.metrics, change=probe.change,
            evidence=list(decision.evidence), summary=check_wording(summary))
        (self.root / PENDING_DIR / f"{pending.entry_id}.json").write_text(
            json.dumps(pending.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        return pending

    # ---------- 拍板 ----------
    def commit(self, pending: PendingEntry, *, approved: bool = False,
               boundary: str = "") -> Optional[Dict[str, Any]]:
        """``approved`` 必须是显式 True；否则按不存处理并留痕。"""
        if approved is not True:
            self.discard(pending, reason="not_approved")
            return None
        entry = pending.to_dict()
        entry["boundary"] = str(boundary or pending.boundary or "").strip()
        entry["committed_at"] = _now()
        with (self.root / ENTRIES_FILE).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._drop_pending(pending.entry_id)
        return entry

    def discard(self, pending: PendingEntry, *, reason: str = "") -> None:
        """丢弃只留轻量痕迹：decision 侧信息 + 指标 + 轨迹 id，不记摘要与改动内容。"""
        trace = {"entry_id": pending.entry_id, "task_key": pending.task_key,
                 "profile_id": pending.profile_id, "baseline_id": pending.baseline_id,
                 "metrics": pending.metrics, "evidence": pending.evidence,
                 "reason": reason or "unknown", "discarded_at": _now()}
        with (self.root / DISCARDED_FILE).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(trace, ensure_ascii=False) + "\n")
        self._drop_pending(pending.entry_id)

    def _drop_pending(self, entry_id: str) -> None:
        path = self.root / PENDING_DIR / f"{entry_id}.json"
        if path.is_file():
            path.unlink()

    # ---------- 读 ----------
    def load(self, entry_id: str) -> PendingEntry:
        path = self.root / PENDING_DIR / f"{entry_id}.json"
        if not path.is_file():
            raise ExperienceError(f"找不到待确认条目: {entry_id}")
        return PendingEntry(**json.loads(path.read_text(encoding="utf-8")))

    def entries(self) -> List[Dict[str, Any]]:
        path = self.root / ENTRIES_FILE
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def search(self, task_key: str = "", keywords: Sequence[str] = (),
               limit: int = 5) -> List[Dict[str, Any]]:
        """按 task_key 精确 + 关键词子串检索；边界与改动说明都参与匹配。"""
        hits: List[Dict[str, Any]] = []
        for entry in self.entries():
            if task_key and entry.get("task_key") != task_key:
                continue
            haystack = " ".join(str(entry.get(k) or "") for k in ("boundary", "summary"))
            haystack += " " + " ".join(sorted(entry.get("change") or {}))
            if keywords and not any(k in haystack for k in keywords if k):
                continue
            hits.append(entry)
            if len(hits) >= max(1, int(limit)):
                break
        return hits


def apply_experience(profile: Any, entry: Dict[str, Any],
                     fields: Optional[Iterable[str]] = None) -> Any:
    """把一条经验的改动**回放到 profile 的副本**上（不改 H₀）。

    只回放 ``limit_to`` 指定的字段；默认拒绝回放 ``rules_ref``——
    规则表换版本属于升级，不属于"这条经验适用"。
    """
    change = entry.get("change") or {}
    allowed = set(fields or change) - {"rules_ref"}
    patch = {k: v.get("to") for k, v in change.items() if k in allowed}
    if not patch:
        return profile
    return profile.apply(patch, profile_id=f"{profile.profile_id}+exp:{entry.get('entry_id', '')}")