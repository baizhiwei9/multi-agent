"""任务存储：SQLite，负责状态机、幂等键与审计。

状态：queued → assigned → succeeded / failed / timeout / canceled
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from . import akdb

TERMINAL_STATES = ("succeeded", "failed", "timeout", "canceled")


class IdempotencyConflict(ValueError):
    """同一个 idempotency_key 被用于不同 capability/action/params 等载荷。"""


def payload_fingerprint(capability: str, action: str, params: Dict[str, Any],
                        labels: Optional[Dict[str, Any]] = None,
                        timeout_s: float = 60, max_retries: int = 0) -> str:
    body = {
        "capability": capability, "action": action, "params": params or {},
        "labels": labels or {}, "timeout_s": float(timeout_s),
        "max_retries": int(max_retries),
    }
    blob = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    capability TEXT NOT NULL,
    action TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    labels TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'queued',
    agent_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    idempotency_key TEXT UNIQUE,
    timeout_s REAL NOT NULL DEFAULT 60,
    max_retries INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    request_fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts REAL NOT NULL,
    event TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_events ON task_events(task_id, id);
CREATE TABLE IF NOT EXISTS mutation_receipts (
    request_id TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    payload_hash TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed',
    receipt TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_method ON mutation_receipts(method, updated DESC);
"""


class TaskStore:
    def __init__(self, path: str = ":memory:"):
        self._path = path
        self._lock = threading.RLock()
        # 连接由 AK-DBman 给：默认 sqlite:///<原库路径>（可用 MULTI_AGENT_TASK_DSN 覆盖）；
        # PRAGMA / WAL / busy_timeout / Row 工厂都在引擎层，这里只管执行与提交。
        self._engine = akdb.engine_for(path, akdb.ENV_TASK)
        self._conn = self._engine.connect()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "request_fingerprint" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN request_fingerprint TEXT")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- 写 ----------
    def create(self, *, capability: str, action: str, params: Dict[str, Any],
               timeout_s: float = 60, max_retries: int = 0,
               idempotency_key: Optional[str] = None,
               labels: Optional[Dict[str, Any]] = None,
               request_id: Optional[str] = None) -> tuple[Dict[str, Any], bool]:
        """返回 (task, created)。命中幂等键时校验载荷；不一致抛 IdempotencyConflict。"""
        now = time.time()
        task_id = "t_" + uuid.uuid4().hex[:16]
        fp = payload_fingerprint(capability, action, params or {}, labels or {},
                                 timeout_s, max_retries)
        with self._lock:
            if idempotency_key:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if row:
                    self._check_fp(row, fp, idempotency_key)
                    return _row_to_task(row), False
            try:
                self._conn.execute(
                    """INSERT INTO tasks (id, capability, action, params, labels, state,
                       attempts, idempotency_key, timeout_s, max_retries, created, updated,
                       request_fingerprint)
                       VALUES (?,?,?,?,?,'queued',0,?,?,?,?,?,?)""",
                    (task_id, capability, action, json.dumps(params, ensure_ascii=False),
                     json.dumps(labels or {}, ensure_ascii=False), idempotency_key,
                     float(timeout_s), int(max_retries), now, now, fp),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if row:
                    self._check_fp(row, fp, idempotency_key)
                    return _row_to_task(row), False
                raise
            self._record_receipt_locked(
                method="submit", request_id=request_id or idempotency_key or task_id,
                payload_hash=fp, status="completed",
                receipt={"task_id": task_id, "capability": capability,
                         "action": action, "idempotency_key": idempotency_key,
                         "created": True})
            # "created" 事件必须与 INSERT 同处一把锁：否则别的线程可以在
            # 这里与本连接交错 execute/commit，sqlite 会报
            # "cannot commit - no transaction is active"。
            self._add_event_locked(task_id, "created", {
                "capability": capability, "action": action,
                "timeout_s": float(timeout_s), "max_retries": int(max_retries),
            })
        return self.get(task_id), True  # type: ignore[return-value]

    def _check_fp(self, row: sqlite3.Row, fp: str, key: str) -> None:
        old = row["request_fingerprint"]
        if old and old != fp:
            raise IdempotencyConflict(
                f"幂等键 {key!r} 已绑定不同载荷（capability/action/params 不一致）")

    # ---------- 持久化回执（幂等/重放/恢复审计） ----------
    def _record_receipt_locked(self, *, method: str, request_id: str,
                               payload_hash: str = "", status: str = "completed",
                               receipt: Optional[Dict[str, Any]] = None) -> None:
        now = time.time()
        rec = json.dumps(receipt or {}, ensure_ascii=False)
        self._conn.execute(
            """INSERT INTO mutation_receipts
               (request_id, method, payload_hash, status, receipt, created, updated)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(request_id) DO UPDATE SET
                 method=excluded.method, payload_hash=excluded.payload_hash,
                 status=excluded.status, receipt=excluded.receipt,
                 updated=excluded.updated""",
            (request_id, method, payload_hash, status, rec, now, now))
        self._conn.commit()

    def record_receipt(self, *, method: str, request_id: str,
                       payload_hash: str = "", status: str = "completed",
                       receipt: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self._record_receipt_locked(method=method, request_id=request_id,
                                        payload_hash=payload_hash, status=status,
                                        receipt=receipt)

    def receipt(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mutation_receipts WHERE request_id=?", (request_id,)
            ).fetchone()
        return _row_to_receipt(row) if row else None

    def receipts(self, limit: int = 100, method: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM mutation_receipts"
        args: List[Any] = []
        if method:
            sql += " WHERE method=?"
            args.append(method)
        sql += " ORDER BY updated DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_receipt(r) for r in rows]

    def add_event(self, task_id: str, event: str, detail: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self._add_event_locked(task_id, event, detail)

    def _add_event_locked(self, task_id: str, event: str,
                          detail: Optional[Dict[str, Any]] = None) -> None:
        self._conn.execute(
            "INSERT INTO task_events(task_id, ts, event, detail) VALUES(?,?,?,?)",
            (task_id, time.time(), event,
             None if detail is None else json.dumps(detail, ensure_ascii=False)))
        self._conn.commit()

    def events(self, task_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, event, detail FROM task_events WHERE task_id=? ORDER BY id",
                (task_id,)).fetchall()
        out = []
        for r in rows:
            detail = r["detail"]
            try:
                detail = json.loads(detail) if detail else None
            except ValueError:
                pass
            out.append({"id": r["id"], "ts": r["ts"], "event": r["event"], "detail": detail})
        return out

    def update(self, task_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        if not fields:
            return self.get(task_id)
        sets, values = _set_clause(fields)
        values.append(task_id)
        with self._lock:
            self._conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", values)
            self._conn.commit()
            if "state" in fields:
                detail = {k: fields[k] for k in ("state", "agent_id", "attempts", "error")
                          if k in fields}
                self._add_event_locked(task_id, str(fields["state"]), detail)
        return self.get(task_id)

    def update_if(self, task_id: str, expect: Dict[str, Any],
                  **fields: Any) -> tuple[Optional[Dict[str, Any]], bool]:
        """条件更新（compare-and-set）：`expect` 里的字段都等于当前值才写。

        返回 (最新快照, 是否写入)。`rowcount=0`（第二条为 False）表示状态已经
        被别的线程改掉（例如 Agent 的迟到结果已把它写成 `succeeded`），调用方
        必须按新快照收尾，不能再无条件覆盖——否则「读状态 → 改状态」之间被抢先
        时，会覆盖掉已经写好的成功结果，同一个任务被执行两遍。
        """
        if not fields:
            return self.get(task_id), False
        sets, values = _set_clause(fields)
        conds, cond_values = [], []
        for key, value in expect.items():
            if key not in _UPDATABLE:
                raise ValueError(f"不允许作为条件字段：{key}")
            # 用 IS 而不是 =：agent_id 可能是 NULL（queued 状态），= 匹配不上
            conds.append(f"{key} IS ?")
            cond_values.append(value)
        values.append(task_id)
        sql = f"UPDATE tasks SET {sets} WHERE id=?"
        if conds:
            sql += " AND " + " AND ".join(conds)
        with self._lock:
            cur = self._conn.execute(sql, values + cond_values)
            written = cur.rowcount > 0
            self._conn.commit()
            if written and "state" in fields:
                detail = {k: fields[k] for k in ("state", "agent_id", "attempts", "error")
                          if k in fields}
                self._add_event_locked(task_id, str(fields["state"]), detail)
        return self.get(task_id), written

    # ---------- 读 ----------
    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _row_to_task(row) if row else None

    def list(self, limit: int = 50, state: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM tasks"
        args: list[Any] = []
        if state:
            sql += " WHERE state=?"
            args.append(state)
        sql += " ORDER BY created DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_task(r) for r in rows]

    def non_terminal(self, limit: int = 200) -> List[Dict[str, Any]]:
        """未完成任务（进程重启后需要重新捡起来）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE state IN ('queued','assigned') "
                "ORDER BY created LIMIT ?", (max(1, min(int(limit), 1000)),)
            ).fetchall()
        return [_row_to_task(r) for r in rows]

    def non_terminal_all(self) -> List[Dict[str, Any]]:
        """全部未完成任务（分页扫描，避免恢复时被单次 LIMIT 截断）。"""
        out: List[Dict[str, Any]] = []
        offset = 0
        page = 500
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE state IN ('queued','assigned') "
                    "ORDER BY created LIMIT ? OFFSET ?", (page, offset)).fetchall()
            if not rows:
                break
            out.extend(_row_to_task(r) for r in rows)
            if len(rows) < page:
                break
            offset += page
        return out

    def recover_possibly_executed_all(self) -> List[Dict[str, Any]]:
        """被恢复流程标记为 recover_possibly_executed 的失败任务。

        HubServer 启动时先跑一次 recover() 会把这类任务写成 failed；之后显式
        allow_reexecute=True 重跑时仍需要能再次找到它们。
        """
        out: List[Dict[str, Any]] = []
        offset = 0
        page = 500
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE state='failed' "
                    "AND error LIKE '%recover_possibly_executed%' "
                    "ORDER BY created LIMIT ? OFFSET ?", (page, offset)).fetchall()
            if not rows:
                break
            for row in rows:
                task = _row_to_task(row)
                err = task.get("error") or {}
                code = err.get("code") if isinstance(err, dict) else None
                if code == "recover_possibly_executed":
                    out.append(task)
            if len(rows) < page:
                break
            offset += page
        return out

    def assigned_load(self) -> Dict[str, int]:
        """按 agent_id 聚合 assigned 任务数，供槽位负载统计（不受 LIMIT 截断）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT agent_id, COUNT(*) n FROM tasks "
                "WHERE state='assigned' AND agent_id IS NOT NULL AND agent_id!='' "
                "GROUP BY agent_id").fetchall()
        return {str(r["agent_id"]): int(r["n"]) for r in rows}

    def assigned_for_agent(self, agent_id: str) -> List[Dict[str, Any]]:
        """某个 Agent 名下处于 assigned 的全部任务（移除 Agent 时精确收尾）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE state='assigned' AND agent_id=? "
                "ORDER BY created", (str(agent_id or ""),)).fetchall()
        return [_row_to_task(r) for r in rows]

    def count_by_state(self) -> Dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT state, COUNT(*) n FROM tasks GROUP BY state").fetchall()
        return {r["state"]: r["n"] for r in rows}


_UPDATABLE = {"state", "agent_id", "attempts", "result", "error", "capability",
              "action", "params", "timeout_s", "max_retries", "labels"}


def _set_clause(fields: Dict[str, Any]) -> tuple[List[str], List[Any]]:
    """把字段名/值编成 `SET a=?, b=?, updated=?`，update / update_if 共用。"""
    sets, values = [], []
    for key, value in fields.items():
        if key not in _UPDATABLE:
            raise ValueError(f"不允许更新字段：{key}")
        if key in ("result", "error", "params", "labels"):
            value = json.dumps(value, ensure_ascii=False)
        sets.append(f"{key}=?")
        values.append(value)
    sets.append("updated=?")
    values.append(time.time())
    return ", ".join(sets), values


def _row_to_receipt(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        receipt = json.loads(row["receipt"]) if row["receipt"] else {}
    except ValueError:
        receipt = {}
    return {
        "request_id": row["request_id"],
        "method": row["method"],
        "payload_hash": row["payload_hash"],
        "status": row["status"],
        "receipt": receipt,
        "created": row["created"],
        "updated": row["updated"],
    }


def _row_to_task(row: sqlite3.Row) -> Dict[str, Any]:
    def _loads(value: Any, default: Any) -> Any:
        if value in (None, ""):
            return default
        try:
            return json.loads(value)
        except ValueError:
            return default

    return {
        "id": row["id"],
        "capability": row["capability"],
        "action": row["action"],
        "params": _loads(row["params"], {}),
        "labels": _loads(row["labels"], {}),
        "state": row["state"],
        "agent_id": row["agent_id"],
        "attempts": row["attempts"],
        "result": _loads(row["result"], None),
        "error": _loads(row["error"], None),
        "idempotency_key": row["idempotency_key"],
        "timeout_s": row["timeout_s"],
        "max_retries": row["max_retries"],
        "created": row["created"],
        "updated": row["updated"],
    }