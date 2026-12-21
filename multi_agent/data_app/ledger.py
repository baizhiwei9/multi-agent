"""LLM cost ledger: every model call is booked; the daily report shows the money.

Collectors are deterministic and cost nothing. Only AI stages (review, blind
verification, adversarial challenge, adjudication, valuation) call `record()`.
Prices are USD per 1M tokens; override with env or register_price()."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from typing import Any, Dict, Optional

__all__ = ["LLMCostLedger", "DEFAULT_PRICES", "register_price", "today_utc"]

DEFAULT_PRICES = {
    "default": (2.0, 8.0),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "deepseek-flash": (0.28, 0.42),
    "deepseek-v3": (0.27, 1.10),
    "deepseek-r1": (0.55, 2.19),
}
_EXTRA: Dict[str, tuple] = {}


def register_price(model: str, usd_in_per_1m: float, usd_out_per_1m: float) -> None:
    _EXTRA[str(model)] = (float(usd_in_per_1m), float(usd_out_per_1m))


def _price(model: str):
    if model in _EXTRA:
        return _EXTRA[model]
    if model in DEFAULT_PRICES:
        return DEFAULT_PRICES[model]
    return DEFAULT_PRICES["default"]


def today_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class LLMCostLedger:
    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=30000")
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS data_app_llm_cost (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                day TEXT NOT NULL,
                domain TEXT NOT NULL,
                run_id TEXT DEFAULT '',
                role TEXT DEFAULT '',
                model TEXT DEFAULT 'default',
                tokens_in INTEGER DEFAULT 0,
                tokens_out INTEGER DEFAULT 0,
                cache_tokens INTEGER DEFAULT 0,
                amount_usd REAL DEFAULT 0,
                amount_cny REAL DEFAULT 0,
                currency TEXT DEFAULT 'CNY',
                note TEXT DEFAULT ''
            )""")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_cost_day_domain ON data_app_llm_cost(day, domain)")
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def record(self, domain: str, run_id: str = "", role: str = "",
               model: str = "default", tokens_in: int = 0,
               tokens_out: int = 0, cache_tokens: int = 0,
               amount_usd: Optional[float] = None, fx: float = 7.2,
               currency: str = "CNY", note: str = "",
               day: Optional[str] = None) -> Dict[str, Any]:
        model = str(model or "default")
        if amount_usd is None:
            pin, pout = _price(model)
            amount_usd = (max(0, int(tokens_in)) * pin + max(0, int(tokens_out)) * pout) / 1_000_000.0
        amount_cny = float(amount_usd) * float(fx)
        at = _now()
        day = day or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        cur = self._conn.execute(
            "INSERT INTO data_app_llm_cost(at, day, domain, run_id, role, model, "
            "tokens_in, tokens_out, cache_tokens, amount_usd, amount_cny, currency, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (at, day, domain, run_id, role, model, int(tokens_in),
             int(tokens_out), int(cache_tokens), float(amount_usd),
             amount_cny, currency, note))
        self._conn.commit()
        return {"id": cur.lastrowid, "day": day, "domain": domain, "model": model,
                "amount_usd": float(amount_usd), "amount_cny": amount_cny}

    def daily_summary(self, domain: Optional[str] = None,
                      day: Optional[str] = None) -> Dict[str, Any]:
        day = day or today_utc()
        where = ["day = ?"]
        args: list = [day]
        if domain:
            where.append("domain = ?")
            args.append(domain)
        sql = "SELECT * FROM data_app_llm_cost WHERE " + " AND ".join(where)
        rows = [dict(r) for r in self._conn.execute(sql, args).fetchall()]
        by_role: Dict[str, Dict[str, float]] = {}
        by_model: Dict[str, Dict[str, float]] = {}
        for r in rows:
            for bucket, key in ((by_role, r["role"] or "(none)"),
                                (by_model, r["model"] or "default")):
                b = bucket.setdefault(key, {"calls": 0, "tokens_in": 0,
                                            "tokens_out": 0, "amount_cny": 0.0})
                b["calls"] += 1
                b["tokens_in"] += int(r["tokens_in"] or 0)
                b["tokens_out"] += int(r["tokens_out"] or 0)
                b["amount_cny"] += float(r["amount_cny"] or 0.0)
        return {
            "day": day, "domain": domain or "(all)",
            "calls": len(rows),
            "tokens_in": sum(int(r["tokens_in"] or 0) for r in rows),
            "tokens_out": sum(int(r["tokens_out"] or 0) for r in rows),
            "amount_usd": round(sum(float(r["amount_usd"] or 0) for r in rows), 6),
            "amount_cny": round(sum(float(r["amount_cny"] or 0) for r in rows), 4),
            "by_role": by_role, "by_model": by_model,
        }

    def budget_status(self, domain: str, day: Optional[str] = None,
                      budget_cny: float = 0.0) -> Dict[str, Any]:
        s = self.daily_summary(domain, day)
        spent = s["amount_cny"]
        budget = float(budget_cny or 0.0)
        ok = True if budget <= 0 else spent <= budget
        return {"domain": domain, "day": s["day"], "spent_cny": spent,
                "budget_cny": budget, "ok": ok,
                "over_by": round(max(0.0, spent - budget), 4) if budget > 0 else 0.0}

    def allow_ai(self, domain: str, day: Optional[str] = None,
                 budget_cny: float = 0.0) -> bool:
        if not budget_cny or budget_cny <= 0:
            return True
        return bool(self.budget_status(domain, day, budget_cny)["ok"])
