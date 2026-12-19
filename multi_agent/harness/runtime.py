"""AgentRuntime 侧的最小记账：只负责把“这次调用”写成事件，不改变任务结果。

事件先进 Hub 的 `db/append` 流（stream=`harness:<run_id>`），由 Coordinator 收尾时
统一读回、合并、出图。观测失败一律吞掉，不影响业务。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ms(start: str, end: str) -> int:
    try:
        a = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
        b = datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
        return max(0, int((b - a).total_seconds() * 1000))
    except ValueError:
        return 0


def _status(ok: bool, result: Any) -> str:
    if not ok:
        return "failed"
    if isinstance(result, dict) and (result.get("degraded") or result.get("no_source")):
        return "degraded"
    return "ok"


def _usage(result: Any) -> tuple[int, float]:
    if not isinstance(result, dict):
        return 0, 0.0
    #: 仓库既有约定是 result["_hub_usage"]（coordinator.py:1409、observability/flow.py）。
    #: 只认 usage/tokens 会让 closeout 的 total_cost 恒为 0，而 runtime_cost.png 有数。
    hu = result.get("_hub_usage")
    if isinstance(hu, dict):
        u = hu.get("usage") or {}
        tokens = int(hu.get("tokens") or u.get("total_tokens") or
                     (int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)))
        cost = float(hu.get("cost") or hu.get("cost_cny") or u.get("cost") or
                     u.get("cost_cny") or 0.0)
        return tokens, cost
    u = result.get("usage") or {}
    tokens = int(result.get("tokens") or u.get("total_tokens") or
                 (int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)))
    cost = float(result.get("cost") or result.get("cost_cny") or 0.0)
    return tokens, cost


def start(meta: Dict[str, Any], capability: str, action: str,
          task_id: str) -> Dict[str, Any]:
    now = _now()
    return {
        "run_id": str(meta.get("run_id") or ""),
        "call_id": task_id or "",
        "parent_call_id": meta.get("parent_call_id"),
        "from_role": meta.get("from_role") or "coordinator",
        "to_role": capability,
        "action": action,
        "attempt": int(meta.get("attempt") or 1),
        "phase": "dispatch",
        "status": "running",
        "time": now,
        "started": now,
        "ended": "",
        "duration_ms": 0,
        "tokens": 0,
        "cost": 0.0,
        "cost_class": "productive",
        "branch": meta.get("branch") or "main",
        "switched_from": meta.get("switched_from"),
        "reason": "",
        "findings": [],
    }


def finish(event: Dict[str, Any], ok: bool, result: Any = None,
           error: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = dict(event)
    now = _now()
    tokens, cost = _usage(result)
    status = _status(ok, result)
    out.update({
        "phase": "return", "status": status, "time": now, "ended": now,
        "duration_ms": _ms(str(out.get("started") or now), now),
        "tokens": tokens, "cost": cost,
        "cost_class": "sunk" if status in ("failed", "degraded", "abandoned") else "productive",
    })
    if error:
        out["reason"] = str(error.get("message") or error.get("code") or "")[:300]
    return out


def emit(client: Any, event: Dict[str, Any]) -> None:
    """把事件写进 Hub 的流；失败只记不抛。"""
    run_id = str(event.get("run_id") or "")
    if not run_id:
        return
    try:
        client.submit("db", "append",
                      {"stream": f"harness:{run_id}", "payload": event},
                      timeout_s=5, wait=False)
    except Exception:  # noqa: BLE001 - 观测不能影响业务
        pass