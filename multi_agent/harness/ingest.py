"""把运行期事件/步骤快照还原成 CallLedger。收尾只认这一套合并规则。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from .ledger import CallLedger
from .schema import CallEvent, Policy

_STATUS_MAP = {"succeeded": "ok", "failed": "failed", "skipped": "skipped",
               "running": "running", "pending": "skipped"}
_TERMINAL = ("ok", "failed", "degraded", "skipped", "abandoned")


def _fmt(value: Any) -> str:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    return str(value or "")


def ledger_from_events(events: List[Dict[str, Any]]) -> CallLedger:
    """dispatch/return 两条事件按 call_id 合并；顺序按首次出现。"""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for ev in events:
        cid = str(ev.get("call_id") or ev.get("task_id") or "")
        if not cid:
            continue
        if cid not in grouped:
            grouped[cid] = []
            order.append(cid)
        grouped[cid].append(ev)

    led = CallLedger()
    for cid in order:
        evs = grouped[cid]
        disp = evs[0]
        ret = next((e for e in reversed(evs) if e.get("phase") == "return"), None)
        final = ret or disp
        status = str(final.get("status") or disp.get("status") or "running")
        cost = float(final.get("cost") or 0.0)
        led.append(CallEvent(
            call_id=cid,
            parent_call_id=disp.get("parent_call_id"),
            from_role=str(disp.get("from_role") or "coordinator"),
            to_role=str(disp.get("to_role") or ""),
            action=str(disp.get("action") or ""),
            attempt=int(disp.get("attempt") or 1),
            status=status,
            transition="return" if ret else "dispatch",
            started=str(disp.get("started") or disp.get("time") or ""),
            ended=str(final.get("ended") or ""),
            duration_ms=int(final.get("duration_ms") or 0),
            tokens=int(final.get("tokens") or 0),
            cost=cost,
            cost_class=("sunk" if status in ("failed", "degraded", "abandoned")
                        else "productive"),
            branch=str(disp.get("branch") or "main"),
            switched_from=disp.get("switched_from"),
            reason=str(final.get("reason") or ""),
            findings=list(final.get("findings") or []),
        ))
    return led


def ledger_from_steps(steps: Dict[str, Any], spec: Optional[Dict[str, Any]] = None) -> CallLedger:
    """没有运行期事件时的兜底：从 run.steps + 流水线声明还原拓扑。"""
    spec = spec or {}
    by_name = {s.get("name"): s for s in (spec.get("steps") or []) if s.get("name")}
    led = CallLedger()
    for name, rec in (steps or {}).items():
        s = by_name.get(name) or {}
        deps = s.get("depends_on") or []
        parent = deps[0] if deps else None
        status = _STATUS_MAP.get(str((rec or {}).get("state")), "running")
        started = _fmt((rec or {}).get("started"))
        ended = _fmt((rec or {}).get("ended"))
        cost = float((rec or {}).get("cost") or 0.0)
        led.append(CallEvent(
            call_id=name,
            parent_call_id=parent,
            from_role=(by_name.get(parent, {}).get("capability") or "coordinator"),
            to_role=(s.get("capability") or name),
            action=(s.get("action") or ""),
            attempt=int((rec or {}).get("attempts") or 1),
            status=status,
            transition="dispatch" if status not in _TERMINAL else "return",
            started=started, ended=ended,
            duration_ms=int((rec or {}).get("duration_ms") or 0),
            tokens=int((rec or {}).get("tokens") or 0),
            cost=cost,
            cost_class=("sunk" if status in ("failed", "degraded", "abandoned")
                        else "productive"),
        ))
    return led


def policy_from_spec(spec: Optional[Dict[str, Any]]) -> Policy:
    spec = spec or {}
    steps = spec.get("steps") or []
    max_calls = 0
    for s in steps:
        n = 1 + int(s.get("max_retries") or 0)
        fo = s.get("foreach") or {}
        if fo:
            n *= max(1, int(fo.get("max") or 1))
        max_calls += n
    return Policy(max_calls=max(1, max_calls),
                  max_depth=max(1, len(steps)),
                  max_width=max(1, int(spec.get("concurrency") or 1)))