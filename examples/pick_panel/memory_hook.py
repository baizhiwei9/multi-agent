"""选股面板 → 决策记忆接线：出名单就落盘，持有期到期用真实行情结算，下次开局先回看。

为什么接在这里
--------------
`multi_agent.integrations.memory` 早就写好了（record/settle/recall，缺价挂 pending），
但没有任何一条流水线 import 它——选股每周出名单、下周重新出，谁也不知道上周那 5 只
后来涨没涨。接线只做三件事，不重写记忆模块本身：

1. **落盘口径**：只记 verdict == 「可买」的票；「等确认」「不能买」不落决策，
   否则会把观察当成仓位，结算出来的胜率没有意义。
2. **价格**：`price_at` 只取席位证据里**决策日当天**的收盘价；取不到就传 None，
   由 memory 判 `missing_price_at`，**不拿别的日子的价格顶上**。
3. **可追溯**：basis 写「几席命中 + 前两条理由」，run_id 用面板 run_id，
   model 写 `rule`（面板本身零 token），as_of 用数据日而不是执行日。

零 token：本模块只调 memory 的纯 Python 动作。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from multi_agent.integrations import memory


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def price_of(rec: Dict[str, Any]) -> Optional[float]:
    """从一条候选的多份 evidence 里挑决策日收盘价；没有就 None（不猜）。"""
    as_of = str(rec.get("as_of") or "")
    for ev in rec.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        ev_day = str(ev.get("as_of") or "")
        if as_of and ev_day and ev_day != as_of:
            continue
        for key in ("close", "price", "last", "close_price"):
            val = _num(ev.get(key))
            if val is not None:
                return val
    return None


def record_pool(pool: Sequence[Dict[str, Any]], verdicts: Sequence[Dict[str, Any]], *,
                db_path: str, run_id: str = "", horizon_days: int = 20,
                model: str = "rule", as_of: str = "") -> Dict[str, Any]:
    """把「可买」的候选逐只落进决策库；返回记录清单与被跳过的原因。"""
    by_code = {str(v.get("code") or ""): v for v in verdicts or []}
    recorded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []      # 口径内不记：非「可买」
    failed: List[Dict[str, Any]] = []       # 该记但没记上：库打不开 / 写失败
    missing_price: List[Dict[str, Any]] = []  # 已落盘但缺决策日价，到期会 missing_price_at
    for rec in pool or []:
        code = str(rec.get("code") or "")
        if not code:
            continue
        verdict = (by_code.get(code) or {}).get("verdict") or "无判定"
        if verdict != "可买":
            skipped.append({"code": code, "name": rec.get("name"), "why": verdict})
            continue
        price_at = price_of(rec)
        if price_at is None:
            missing_price.append({"code": code, "name": rec.get("name"),
                                  "why": "决策日缺收盘价，落盘后到期将判 missing_price_at"})
        reasons = [str(x) for x in (rec.get("reasons") or [])][:2]
        basis = "；".join(reasons)[:200] or f"{rec.get('seats_n') or 0} 席命中"
        params = {"symbol": code, "direction": "long", "horizon_days": int(horizon_days),
                  "basis": basis, "run_id": run_id, "model": model,
                  "price_at": price_at, "db_path": db_path}
        if as_of:
            params["as_of"] = as_of
        try:
            out = memory.record(params)
        except Exception as exc:  # noqa: BLE001 - 单只写失败不该炸掉整张面板
            out = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        if out.get("ok"):
            recorded.append({"code": code, "id": out.get("id"), "created": out.get("created"),
                             "due_date": out.get("due_date")})
        else:
            failed.append({"code": code, "name": rec.get("name"),
                           "why": out.get("error") or "record 失败"})
    return {"ok": not failed, "run_id": run_id, "recorded": recorded, "skipped": skipped,
            "failed": failed, "missing_price": missing_price,
            "recorded_count": len(recorded), "skipped_count": len(skipped),
            "failed_count": len(failed)}


def recall_pool(pool: Sequence[Dict[str, Any]], db_path: str, limit: int = 3) -> Dict[str, Any]:
    """按候选代码逐只召回最近决策（含已结算收益），供报告/裁决引用。"""
    items: List[Dict[str, Any]] = []
    for rec in pool or []:
        code = str(rec.get("code") or "")
        if not code:
            continue
        out = memory.recall({"symbol": code, "limit": limit, "db_path": db_path})
        for row in out.get("items") or []:
            items.append({"code": code, "name": rec.get("name"),
                          "as_of": row.get("as_of"), "direction": row.get("direction"),
                          "status": row.get("status"), "due_date": row.get("due_date"),
                          "realized_return": row.get("realized_return"),
                          "alpha": row.get("alpha"),
                          "reflection": row.get("reflection")})
    return {"ok": True, "count": len(items), "items": items}


def settle_from_file(db_path: str, path: str, as_of: str = "") -> Dict[str, Any]:
    """用外部准备好的价格文件结算到期决策。

    文件格式：`{"prices": {"600059.SH": {"2026-12-20": 12.3}}, "benchmark": {...}}`。
    价格必须由调用方（DataHub）取好——记忆模块不当第二个数据源。
    """
    p = Path(path)
    if not p.exists():
        return {"ok": False, "error": f"价格文件不存在：{path}"}
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"价格文件解析失败：{type(e).__name__}: {e}"}
    params: Dict[str, Any] = {"prices": payload.get("prices") or {},
                              "benchmark": payload.get("benchmark") or {},
                              "db_path": db_path}
    if as_of:
        params["as_of"] = as_of
    return memory.settle(params)


def brief(items: Sequence[Dict[str, Any]], limit: int = 5) -> str:
    """把召回结果压成几行，供 Markdown 报告直接用（无数据就说明无）。"""
    if not items:
        return "- 决策库无历史（或本批候选首次出现）"
    lines = []
    for it in list(items)[:limit]:
        ret = it.get("realized_return")
        ret_s = "-" if ret is None else f"{ret * 100:+.2f}%"
        lines.append(f"- {it.get('code')} {it.get('name') or ''}：{it.get('as_of')} "
                     f"{it.get('direction')}，{it.get('status')}，收益 {ret_s}")
    return "\n".join(lines)