"""调用账本：只追加、按 seq 排序；角色汇总是视图，不是另一本账。"""
from __future__ import annotations

import json
from collections import Counter
from typing import Any, Dict, List, Optional

from .schema import CallEvent, Policy


class CallLedger:
    def __init__(self) -> None:
        self.events: List[CallEvent] = []

    # ---------- 写 ----------
    def append(self, event: CallEvent) -> CallEvent:
        event.seq = len(self.events) + 1
        self.events.append(event)
        return event

    def latest(self, call_id: str) -> Optional[CallEvent]:
        for ev in reversed(self.events):
            if ev.call_id == call_id:
                return ev
        return None

    def by_call(self, call_id: str) -> List[CallEvent]:
        return [ev for ev in self.events if ev.call_id == call_id]

    # ---------- 读 ----------
    def summary(self) -> Dict[str, Any]:
        costs = [float(ev.cost or 0) for ev in self.events]
        sunk = [float(ev.cost or 0) for ev in self.events if ev.cost_class == "sunk"]
        counts = Counter(ev.status for ev in self.events)
        return {
            "total_calls": len(self.events),
            "retries": sum(1 for ev in self.events if ev.attempt > 1),
            "ok": counts.get("ok", 0),
            "failed": counts.get("failed", 0),
            "degraded": counts.get("degraded", 0),
            "skipped": counts.get("skipped", 0),
            "abandoned": counts.get("abandoned", 0),
            "total_cost": round(sum(costs), 6),
            "productive_cost": round(sum(costs) - sum(sunk), 6),
            "sunk_cost": round(sum(sunk), 6),
            "tokens": sum(int(ev.tokens or 0) for ev in self.events),
        }

    def roles(self) -> List[Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for ev in self.events:
            r = out.setdefault(ev.to_role, {
                "role": ev.to_role, "calls": 0, "retries": 0,
                "ok": 0, "failed": 0, "degraded": 0, "skipped": 0,
                "tokens": 0, "cost": 0.0, "sunk": 0.0, "children": [],
            })
            r["calls"] += 1
            if ev.attempt > 1:
                r["retries"] += 1
            if ev.status in r:
                r[ev.status] += 1
            r["tokens"] += int(ev.tokens or 0)
            r["cost"] += float(ev.cost or 0)
            if ev.cost_class == "sunk":
                r["sunk"] += float(ev.cost or 0)
            r["children"].append(ev.call_id)
        for r in out.values():
            r["cost"] = round(r["cost"], 6)
            r["sunk"] = round(r["sunk"], 6)
        return sorted(out.values(), key=lambda x: (-x["cost"], x["role"]))

    def limits(self, policy: Policy) -> Dict[str, Any]:
        used = len(self.events)
        spent = round(sum(float(ev.cost or 0) for ev in self.events), 6)
        return {
            "max_calls": policy.max_calls,
            "used_calls": used,
            "remaining_calls": max(0, policy.max_calls - used),
            "max_cost": policy.max_cost,
            "used_cost": spent,
            "remaining_cost": (None if policy.max_cost is None
                               else round(max(0.0, policy.max_cost - spent), 6)),
            "calls_exceeded": used > policy.max_calls,
            "cost_exceeded": (policy.max_cost is not None and spent > policy.max_cost),
            "currency": policy.currency,
        }

    def to_dict(self, *, run_id: str, subject: str, goal: str = "",
                policy: Optional[Policy] = None, as_of: str = "") -> Dict[str, Any]:
        policy = policy or Policy()
        return {
            "run_id": run_id,
            "subject": subject,
            "goal": goal,
            "as_of": as_of,
            "order": "call",
            "policy": policy.to_dict(),
            "summary": self.summary(),
            "limits": self.limits(policy),
            "roles": self.roles(),
            "calls": [ev.to_dict() for ev in self.events],
        }

    # ---------- 落盘 ----------
    def write_jsonl(self, path: str) -> str:
        with open(path, "w", encoding="utf-8") as fh:
            for ev in self.events:
                fh.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
        return path

    @classmethod
    def load_jsonl(cls, path: str) -> "CallLedger":
        led = cls()
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    led.events.append(CallEvent(**json.loads(line)))
        return led