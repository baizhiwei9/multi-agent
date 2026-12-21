"""Run registry for data-app jobs (persisted so the plugin page can poll)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

__all__ = ["RunStore"]

_FIELDS = ("status", "started_at", "finished_at", "result_json", "error")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class RunStore:
    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=30000")
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS data_app_runs (
                run_id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                entry TEXT DEFAULT '',
                params_json TEXT DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'queued',
                created_at TEXT NOT NULL,
                started_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                result_json TEXT DEFAULT '',
                error TEXT DEFAULT ''
            )""")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_domain ON data_app_runs(domain, created_at)")
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def create(self, domain: str, entry: Optional[str] = None,
               params: Optional[Dict[str, Any]] = None) -> str:
        run_id = dt.datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]
        self._conn.execute(
            "INSERT INTO data_app_runs(run_id, domain, entry, params_json, status, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (run_id, domain, entry or "", json.dumps(params or {}, ensure_ascii=False, default=str),
             "queued", _now()))
        self._conn.commit()
        return run_id

    def update(self, run_id: str, **fields) -> None:
        sets, args = [], []
        for k, v in fields.items():
            if k not in _FIELDS:
                raise KeyError(f"cannot update run field {k!r}")
            sets.append(f"{k} = ?")
            args.append(v)
        if not sets:
            return
        args.append(run_id)
        self._conn.execute("UPDATE data_app_runs SET " + ", ".join(sets) + " WHERE run_id = ?", args)
        self._conn.commit()

    def get(self, run_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute("SELECT * FROM data_app_runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row(row) if row else None

    def list(self, domain: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        if domain:
            rows = self._conn.execute(
                "SELECT * FROM data_app_runs WHERE domain = ? ORDER BY created_at DESC LIMIT ?",
                (domain, int(limit))).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM data_app_runs ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._row(r) for r in rows]

    def counts(self, domain: Optional[str] = None) -> Dict[str, int]:
        out: Dict[str, int] = {}
        rows = self._conn.execute(
            "SELECT status, COUNT(*) c FROM data_app_runs" + (" WHERE domain = ?" if domain else "") +
            " GROUP BY status", ((domain,) if domain else ())).fetchall()
        for r in rows:
            out[r["status"]] = int(r["c"])
        return out

    def _row(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["params"] = json.loads(d.pop("params_json") or "{}")
        except (TypeError, ValueError):
            d["params"] = {}
        raw = d.pop("result_json") or ""
        try:
            d["result"] = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            d["result"] = raw
        return d
