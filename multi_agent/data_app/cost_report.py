"""Cost-only daily report template: AI spend only, no news summary."""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional

__all__ = ["render_cost_report", "COST_TEMPLATE"]

COST_TEMPLATE = """# AI 费用日报 · {day}

- 当天 AI 花费：**¥{amount_cny:.4f}**（USD {amount_usd:.6f}）
- 调用次数：{calls} 次；输入 {tokens_in} tok；输出 {tokens_out} tok
- 预算：{budget_text}

## 按数据域

{by_domain}

## 按角色

{by_role}
"""


def _bucket_lines(bucket: Dict[str, Dict[str, Any]]) -> str:
    if not bucket:
        return "- （无）"
    keys = sorted(bucket, key=lambda k: -float(bucket[k].get("amount_cny", 0) or 0))
    out = []
    for name in keys:
        v = bucket[name]
        out.append("- " + str(name) + "：¥%.4f / %d 次" % (
            float(v.get("amount_cny", 0) or 0), int(v.get("calls", 0) or 0)))
    return "\n".join(out)


def _by_domain(ledger, day: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    try:
        rows = ledger._conn.execute(
            "SELECT domain, COUNT(*), SUM(amount_cny) FROM data_app_llm_cost "
            "WHERE day = ? GROUP BY domain", (day,)).fetchall()
        for r in rows:
            out[str(r[0])] = {"calls": int(r[1]), "amount_cny": float(r[2] or 0)}
    except sqlite3.Error:
        pass
    return out


def render_cost_report(ledger, domain: Optional[str] = None,
                       day: Optional[str] = None,
                       budget_cny: float = 0.0) -> str:
    s = ledger.daily_summary(domain, day)
    budget = float(budget_cny or 0.0)
    if budget > 0:
        ok = s["amount_cny"] <= budget
        budget_text = "¥%.2f / 天，%s" % (
            budget, "正常" if ok else "超预算 ¥%.4f（建议关掉该域 AI 阶段）" % (s["amount_cny"] - budget))
    else:
        budget_text = "未设置上限"
    return COST_TEMPLATE.format(
        day=s["day"], amount_cny=s["amount_cny"], amount_usd=s["amount_usd"],
        calls=s["calls"], tokens_in=s["tokens_in"], tokens_out=s["tokens_out"],
        budget_text=budget_text, by_domain=_bucket_lines(_by_domain(ledger, s["day"])),
        by_role=_bucket_lines(s["by_role"]))
