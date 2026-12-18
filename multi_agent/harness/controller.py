"""StudyController：应用只填角色任务与策略，控制器负责派单、预算、分支与收尾。"""
from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from .ledger import CallLedger
from .schema import CallEvent, Policy


class BudgetExceeded(RuntimeError):
    def __init__(self, reason: str, limits: Dict[str, Any]):
        super().__init__(reason)
        self.reason = reason
        self.limits = limits


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ms(start: str, end: str) -> int:
    try:
        a = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
        b = datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
        return max(0, int((b - a).total_seconds() * 1000))
    except ValueError:
        return 0


class StudyController:
    """一次分析的控制器：账本 + 预算 + 分支。不替应用决定业务，只保证可追溯。"""

    def __init__(self, goal: str, subject: str, *,
                 policy: Optional[Policy] = None, run_id: Optional[str] = None,
                 as_of: Optional[str] = None) -> None:
        self.goal = goal
        self.subject = subject
        self.policy = policy or Policy()
        self.run_id = run_id or "h_" + uuid.uuid4().hex[:10]
        self.as_of = as_of or datetime.now().strftime("%Y-%m-%d")
        self.ledger = CallLedger()
        self._depth: Dict[str, int] = {}
        self._next_id = 0
        self._round = 0

    # ---------- 预算 ----------
    def _check(self, parent: Optional[str]) -> int:
        limits = self.ledger.limits(self.policy)
        if limits["calls_exceeded"] or len(self.ledger.events) >= self.policy.max_calls:
            raise BudgetExceeded("超过最大调用次数", limits)
        depth = self._depth.get(parent or "", -1) + 1
        if depth > self.policy.max_depth:
            raise BudgetExceeded("超过最大调用深度", limits)
        siblings = 1 + sum(1 for ev in self.ledger.events if ev.parent_call_id == parent)
        if siblings > self.policy.max_width:
            raise BudgetExceeded("超过同层最大宽度", limits)
        return depth

    # ---------- 派单 ----------
    def dispatch(self, to_role: str, action: str, *, parent: Optional[str] = None,
                 from_role: Optional[str] = None, branch: str = "main",
                 findings: Optional[List[Dict[str, Any]]] = None) -> CallEvent:
        depth = self._check(parent)
        parent_ev = self.ledger.latest(parent) if parent else None
        self._next_id += 1
        ev = CallEvent(
            call_id="c%02d" % self._next_id,
            parent_call_id=parent,
            from_role=from_role or (parent_ev.to_role if parent_ev else "user"),
            to_role=to_role, action=action, branch=branch,
            started=_now(), findings=list(findings or []),
        )
        self._depth[ev.call_id] = depth
        self.ledger.append(ev)
        return ev

    def finish(self, call_id: str, status: str = "ok", *, tokens: int = 0,
               cost: float = 0.0, findings: Optional[List[Dict[str, Any]]] = None,
               reason: str = "") -> CallEvent:
        ev = self.ledger.latest(call_id)
        if ev is None:
            raise KeyError("unknown call_id: %s" % call_id)
        ev.status = status
        ev.ended = _now()
        ev.duration_ms = _ms(ev.started, ev.ended)
        ev.tokens += int(tokens or 0)
        ev.cost += float(cost or 0)
        ev.cost_class = "sunk" if status in ("failed", "degraded", "abandoned") else "productive"
        if reason:
            ev.reason = reason
        if findings:
            ev.findings.extend(findings)
        return ev

    def retry(self, call_id: str, *, reason: str = "") -> CallEvent:
        old = self.ledger.latest(call_id)
        if old is None:
            raise KeyError("unknown call_id: %s" % call_id)
        if len(self.ledger.events) >= self.policy.max_calls:
            raise BudgetExceeded("超过最大调用次数", self.ledger.limits(self.policy))
        depth = self._depth.get(call_id, 0)
        ev = CallEvent(
            call_id=call_id, parent_call_id=old.parent_call_id,
            from_role=old.from_role, to_role=old.to_role, action=old.action,
            attempt=old.attempt + 1, transition="retry", branch=old.branch,
            started=_now(), reason=reason,
        )
        self._depth[call_id] = depth
        self.ledger.append(ev)
        return ev

    def switch(self, from_call_id: str, to_role: str, action: str, *,
               reason: str = "", from_role: Optional[str] = None,
               branch: Optional[str] = None) -> CallEvent:
        src = self.ledger.latest(from_call_id)
        if src is None:
            raise KeyError("unknown call_id: %s" % from_call_id)
        depth = self._check(from_call_id)
        if src.status in ("running", "ok"):
            src.status = "abandoned"
            src.cost_class = "sunk"
        self._next_id += 1
        ev = CallEvent(
            call_id="c%02d" % self._next_id,
            parent_call_id=from_call_id,
            from_role=from_role or src.to_role, to_role=to_role, action=action,
            transition="switch", switched_from=from_call_id,
            branch=branch or (src.branch + "-alt"), started=_now(), reason=reason,
        )
        self._depth[ev.call_id] = depth
        self.ledger.append(ev)
        return ev

    # ---------- 停止 ----------
    def decide(self) -> Dict[str, Any]:
        limits = self.ledger.limits(self.policy)
        reasons = []
        if limits["calls_exceeded"]:
            reasons.append("calls")
        if limits["cost_exceeded"]:
            reasons.append("cost")
        if self._round >= self.policy.max_rounds:
            reasons.append("rounds")
        return {"decision": "stop" if reasons else "continue",
                "reasons": reasons, "limits": limits}

    def next_round(self) -> int:
        self._round += 1
        return self._round

    # ---------- 收尾 ----------
    def closeout(self, out_dir: str, *, title: Optional[str] = None) -> Dict[str, Any]:
        from .closeout import write
        return write(self.ledger, out_dir, subject=self.subject, run_id=self.run_id,
                     policy=self.policy, goal=self.goal, as_of=self.as_of, title=title)