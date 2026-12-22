"""面板的费用视图：按角色、按轮次（一次派活）累计模型花费。

数据来源是 `observability.usage_store` 的跨进程账本。AgentRuntime 在调用 handler
前会写入 usage_context（task_id / capability / round / app），`llm.chat` 每次调用
把上下文一起落到账本；面板只做筛选与汇总，不猜价格。

口径沿用 `UsageLedger.summary()`：端点回包里的真实 usage × `config/llm.json`
单价；没回 usage 的调用只计次数，未定价模型按 0 计并标出来。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set

from ..observability import usage_store


def _event_role(ev: Dict[str, Any]) -> str:
    return str(ev.get("capability") or ev.get("caller") or "").strip()


def _event_round(ev: Dict[str, Any]) -> str:
    return str(ev.get("round") or ev.get("task_id") or "").strip()


def _matches_app(ev: Dict[str, Any], app_name: str, roles: Set[str],
                 task_ids: Set[str]) -> bool:
    """判断一条用量事件是否属于这个应用。

    - 带 `app` 标记的，必须与当前应用一致；
    - 带 `task_id` 的，任务属于本应用就认；
    - 没有会话/任务上下文的（旧账本或应用直接调用），按角色名/调用方兜底。
    """
    app = str(ev.get("app") or "").strip()
    if app and app_name:
        return app == app_name
    task_id = str(ev.get("task_id") or "").strip()
    if task_id and task_id in task_ids:
        return True
    role = _event_role(ev)
    return bool(role and role in roles)


def _group_round(ev: Dict[str, Any]) -> str:
    return _event_round(ev) or "未归属轮次"


def _roles_in(events: Iterable[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for ev in events:
        role = _event_role(ev)
        if role and role not in out:
            out.append(role)
    return out


def collect_cost(*, app_name: str, roles: Iterable[str],
                 task_ids: Iterable[str] = (), hours: float = 24 * 7,
                 now: Optional[datetime] = None,
                 root: Optional[Any] = None) -> Dict[str, Any]:
    """本应用最近 `hours` 小时的费用，带角色分项与轮次分项。"""
    now = now or datetime.now().astimezone()
    start = now - timedelta(hours=float(hours))
    role_set = {str(r) for r in roles if r}
    task_set = {str(t) for t in task_ids if t}
    events = [ev for ev in usage_store.events_between(start, now, root=root)
              if _matches_app(ev, app_name, role_set, task_set)]
    overall = usage_store.summarize_events(events)

    by_role: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        role = _event_role(ev)
        if role:
            by_role.setdefault(role, []).append(ev)
    role_rows: List[Dict[str, Any]] = []
    for role, rows in by_role.items():
        total = usage_store.summarize_events(rows)
        role_rows.append({"role": role, "total": total.get("total", 0.0),
                          "calls": total.get("calls", 0),
                          "events": total.get("events", 0),
                          "missing": list(total.get("missing") or []),
                          "models": [r.get("model") for r in (total.get("rows") or [])]})
    role_rows.sort(key=lambda r: (-float(r["total"]), r["role"]))

    by_round: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        by_round.setdefault(_group_round(ev), []).append(ev)
    rounds: List[Dict[str, Any]] = []
    for round_id, rows in by_round.items():
        total = usage_store.summarize_events(rows)
        task_groups: Dict[str, List[Dict[str, Any]]] = {}
        for ev in rows:
            task_id = str(ev.get("task_id") or "").strip()
            if task_id:
                task_groups.setdefault(task_id, []).append(ev)
        by_task: Dict[str, Dict[str, Any]] = {}
        for task_id, task_rows in task_groups.items():
            task_total = usage_store.summarize_events(task_rows)
            by_task[task_id] = {
                "total": task_total.get("total", 0.0),
                "calls": task_total.get("calls", 0),
                "events": task_total.get("events", 0),
                "missing": list(task_total.get("missing") or []),
            }
        rounds.append({
            "round": round_id,
            "total": total.get("total", 0.0),
            "currency": total.get("currency") or overall.get("currency") or "CNY",
            "calls": total.get("calls", 0),
            "events": total.get("events", 0),
            "metered": total.get("metered", 0),
            "unmetered": total.get("unmetered", 0),
            "failed": total.get("failed", 0),
            "missing": list(total.get("missing") or []),
            "roles": _roles_in(rows),
            "tasks": sorted({str(e.get("task_id")) for e in rows
                             if e.get("task_id")}),
            "by_task": by_task,
            "since": min((str(e.get("ts") or "") for e in rows), default=""),
            "until": max((str(e.get("ts") or "") for e in rows), default=""),
        })
    rounds.sort(key=lambda r: (r.get("until") or "", r.get("round") or ""), reverse=True)
    latest_round = rounds[0] if rounds else None
    return {
        "source": "usage_store",
        "window_hours": float(hours),
        "since": start.isoformat(timespec="seconds"),
        "until": now.isoformat(timespec="seconds"),
        "currency": overall.get("currency") or "CNY",
        "total": overall.get("total", 0.0),
        "events": overall.get("events", 0),
        "metered": overall.get("metered", 0),
        "unmetered": overall.get("unmetered", 0),
        "failed": overall.get("failed", 0),
        "calls": overall.get("calls", 0),
        "missing": list(overall.get("missing") or []),
        "roles": role_rows,
        "rounds": rounds[:30],
        "latest_round": latest_round,
    }
