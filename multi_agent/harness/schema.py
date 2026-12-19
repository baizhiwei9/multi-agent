"""Harness 数据契约：一次调用一条事件，一条事件只属于一个角色。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

STATUSES = ("running", "ok", "failed", "degraded", "skipped", "abandoned")
TRANSITIONS = ("dispatch", "return", "retry", "switch", "backtrack")


@dataclass
class CallEvent:
    """账本事件。

    seq 是**调用发生顺序**，不是角色分组、也不是事后按时间重排；
    call_id 在重试时保持不变，attempt 递增；换假设/换方法用 switch，
    switched_from 指回被放弃的那次调用。
    """
    seq: int = 0
    call_id: str = ""
    parent_call_id: Optional[str] = None
    from_role: str = ""
    to_role: str = ""
    action: str = ""
    attempt: int = 1
    status: str = "running"
    transition: str = "dispatch"
    started: str = ""
    ended: str = ""
    duration_ms: int = 0
    tokens: int = 0
    cost: float = 0.0
    cost_class: str = "productive"       # productive | sunk
    branch: str = "main"
    switched_from: Optional[str] = None
    reason: str = ""
    findings: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Policy:
    """预算：应用只填这四个数，不写编排。"""
    max_calls: int = 64
    max_depth: int = 6
    max_width: int = 8
    max_rounds: int = 7
    max_cost: Optional[float] = None
    currency: str = "CNY"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)