"""面板任务库：持久化任务队列（SQLite / MySQL）。

为什么要有任务库
----------------
面板原来派活是「找到了在线席位就提交，没有就报 agent_offline」。人盯着面板时
可以等空闲 Agent 再派，但一批提示词 / 图片处理任务没法排着队：

- 任务先入库（状态 queued），面板页上始终看得见还欠多少条；
- 后台 worker 按 `task_queue.concurrency`（默认 10）把任务提交给 Hub；
- Hub 没空 / 没在线 / 暂时连不上时任务留在库里，不丢、不重复提交；
- 完成后状态落成 succeeded，失败 / 超时落成 failed；
- 每天 `nightly` 时间巡检一次：把卡住的 running、未达重试上限的 failed
  重新排队，未完成的任务接着做。

存储后端
--------
`sqlite`（默认，零依赖）和 `mysql`（需要 `PyMySQL`）。两种后端同一套状态机、
同一套接口，面板页面不用关心是哪一个。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

UNFINISHED_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("succeeded", "failed", "canceled")
ALL_STATUSES = UNFINISHED_STATUSES + TERMINAL_STATUSES

_COLUMNS = (
    "id", "capability", "action", "params", "agent_id", "model_kind", "source",
    "kind", "status", "attempts", "max_attempts", "hub_task_id", "result", "error",
    "idempotency_key", "hub_idem_key", "lease_owner", "lease_expires_at",
    "round_id", "created_at", "updated_at", "started_at",
    "finished_at", "next_run_at",
)
_UPDATABLE = {
    "capability", "action", "params", "agent_id", "model_kind", "source",
    "kind", "status", "attempts", "max_attempts", "hub_task_id", "result", "error",
    "hub_idem_key", "lease_owner", "lease_expires_at",
    "round_id", "updated_at", "started_at", "finished_at", "next_run_at",
}


class TaskQueueError(RuntimeError):
    """任务库不可用 / 配置错误（可读错误，不静默降级）。"""


def _table_name(value: str) -> str:
    value = str(value or "")
    if not value or not value.replace("_", "").isalnum() or not value[0].isalpha():
        raise TaskQueueError(f"非法表名：{value!r}")
    return value


class TaskQueue:
    """持久化任务库。线程安全；所有 SQL 通过同一把锁串行。"""

    def __init__(self, config: Dict[str, Any], base_dir: str = ""):
        self.cfg = dict(config or {})
        self.backend = str(self.cfg.get("backend") or "sqlite").strip().lower()
        if self.backend not in ("sqlite", "mysql"):
            raise TaskQueueError(f"未知任务库后端：{self.backend!r}")
        self.table = _table_name(str(self.cfg.get("table") or "ma_task_queue"))
        self.meta_table = self.table + "_meta"
        self._lock = threading.RLock()
        self._closed = False
        self._conn: Any = None
        self._ph = "?" if self.backend == "sqlite" else "%s"
        self._connect(base_dir)
        self._init_schema()

    # ---------- 连接与 schema ----------
    def _resolve_sqlite_path(self, base_dir: str) -> Path:
        raw = str(self.cfg.get("path") or "").strip()
        if not raw:
            raw = "task_queue.db"
        path = Path(os.path.expandvars(raw)).expanduser()
        if not path.is_absolute():
            path = Path(base_dir or ".").expanduser() / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _connect(self, base_dir: str) -> None:
        if self.backend == "sqlite":
            self._db_path = self._resolve_sqlite_path(base_dir)
            self._conn = sqlite3.connect(str(self._db_path), timeout=30,
                                         check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA busy_timeout=30000")
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
            return
        try:
            import pymysql  # type: ignore
            from pymysql.cursors import DictCursor  # type: ignore
        except ImportError as e:  # pragma: no cover - 环境相关
            raise TaskQueueError(
                "任务库后端 mysql 需要 PyMySQL：pip install PyMySQL") from e
        password = str(self.cfg.get("password") or "")
        env_name = str(self.cfg.get("password_env") or "")
        if env_name:
            password = os.environ.get(env_name, "")
        try:
            self._conn = pymysql.connect(
                host=str(self.cfg.get("host") or "127.0.0.1"),
                port=int(self.cfg.get("port") or 3306),
                user=str(self.cfg.get("user") or ""),
                password=password,
                database=str(self.cfg.get("database") or ""),
                charset="utf8mb4",
                autocommit=False,
                cursorclass=DictCursor,
            )
        except Exception as e:  # noqa: BLE001
            raise TaskQueueError(f"连接 MySQL 失败：{type(e).__name__}: {e}") from e
        self._db_path = None

    @property
    def sqlite_path(self) -> str:
        return str(getattr(self, "_db_path", "") or "")

    def _init_schema(self) -> None:
        if self.backend == "sqlite":
            self._conn.executescript(f"""
CREATE TABLE IF NOT EXISTS {self.table} (
    id TEXT PRIMARY KEY,
    capability TEXT NOT NULL,
    action TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{{}}',
    agent_id TEXT NOT NULL DEFAULT '',
    model_kind TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'panel',
    kind TEXT NOT NULL DEFAULT 'dispatch',
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    hub_task_id TEXT NOT NULL DEFAULT '',
    result TEXT,
    error TEXT,
    idempotency_key TEXT UNIQUE,
    hub_idem_key TEXT NOT NULL DEFAULT '',
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at REAL,
    round_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    next_run_at REAL
);
CREATE INDEX IF NOT EXISTS idx_{self.table}_status_created
    ON {self.table}(status, created_at);
CREATE TABLE IF NOT EXISTS {self.meta_table} (
    meta_key TEXT PRIMARY KEY,
    meta_value TEXT
);
""")
            self._conn.commit()
            cols = {str(r.get("name") or "")
                    for r in self._rows(f"PRAGMA table_info({self.table})")}
            for col, ddl in (
                ("kind", "kind TEXT NOT NULL DEFAULT 'dispatch'"),
                ("hub_idem_key", "hub_idem_key TEXT NOT NULL DEFAULT ''"),
                ("lease_owner", "lease_owner TEXT NOT NULL DEFAULT ''"),
                ("lease_expires_at", "lease_expires_at REAL"),
            ):
                if col not in cols:
                    self._exec(
                        f"ALTER TABLE {self.table} ADD COLUMN {ddl}", commit=True)
            return
        self._exec(f"""
CREATE TABLE IF NOT EXISTS {self.table} (
    id VARCHAR(64) PRIMARY KEY,
    capability VARCHAR(191) NOT NULL,
    action VARCHAR(191) NOT NULL,
    params LONGTEXT NOT NULL,
    agent_id VARCHAR(191) NOT NULL DEFAULT '',
    model_kind VARCHAR(32) NOT NULL DEFAULT '',
    source VARCHAR(32) NOT NULL DEFAULT 'panel',
    kind VARCHAR(16) NOT NULL DEFAULT 'dispatch',
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    hub_task_id VARCHAR(191) NOT NULL DEFAULT '',
    result LONGTEXT NULL,
    error TEXT NULL,
    idempotency_key VARCHAR(191) NULL UNIQUE,
    hub_idem_key VARCHAR(191) NOT NULL DEFAULT '',
    lease_owner VARCHAR(191) NOT NULL DEFAULT '',
    lease_expires_at DOUBLE NULL,
    round_id VARCHAR(64) NOT NULL DEFAULT '',
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    started_at DOUBLE NULL,
    finished_at DOUBLE NULL,
    next_run_at DOUBLE NULL,
    INDEX idx_{self.table}_status_created (status, created_at)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
""", commit=True)
        for ddl in (
            "kind VARCHAR(16) NOT NULL DEFAULT 'dispatch'",
            "hub_idem_key VARCHAR(191) NOT NULL DEFAULT ''",
            "lease_owner VARCHAR(191) NOT NULL DEFAULT ''",
            "lease_expires_at DOUBLE NULL",
        ):
            try:
                self._exec(
                    f"ALTER TABLE {self.table} ADD COLUMN {ddl}", commit=True)
            except Exception as e:  # noqa: BLE001 - 已有该列时 MySQL 报 Duplicate column
                if "Duplicate column" not in str(e) and "duplicate" not in str(e).lower():
                    raise
        self._exec(f"""
CREATE TABLE IF NOT EXISTS {self.meta_table} (
    meta_key VARCHAR(64) PRIMARY KEY,
    meta_value TEXT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
""", commit=True)

    # ---------- SQL 小工具 ----------
    def _sql(self, sql: str) -> str:
        if self.backend == "mysql":
            return sql.replace("?", "%s")
        return sql

    def _exec(self, sql: str, args: tuple = (), commit: bool = False):
        with self._lock:
            if self.backend == "mysql":
                try:
                    self._conn.ping(reconnect=True)
                except Exception:  # pragma: no cover - 连接已坏时交给 execute 报错
                    pass
            cur = self._conn.cursor()
            try:
                cur.execute(self._sql(sql), args)
                if commit:
                    self._conn.commit()
            except Exception:
                try:
                    self._conn.rollback()
                except Exception:  # pragma: no cover - 连接已坏
                    pass
                raise
            return cur

    def _rows(self, sql: str, args: tuple = ()) -> List[Dict[str, Any]]:
        cur = self._exec(sql, args)
        try:
            data = cur.fetchall()
        finally:
            cur.close()
        out = []
        for row in data:
            out.append(dict(row) if not isinstance(row, dict) else row)
        return out

    def _row(self, row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        raw_params = d.get("params")
        if isinstance(raw_params, str):
            try:
                d["params"] = json.loads(raw_params or "{}")
            except (TypeError, ValueError):
                d["params"] = {}
        elif raw_params is None:
            d["params"] = {}
        raw_result = d.get("result")
        if isinstance(raw_result, str):
            try:
                d["result"] = json.loads(raw_result) if raw_result else None
            except (TypeError, ValueError):
                d["result"] = raw_result
        d["attempts"] = int(d.get("attempts") or 0)
        d["max_attempts"] = int(d.get("max_attempts") or 1)
        d["kind"] = str(d.get("kind") or "dispatch")
        d["unfinished"] = d.get("status") in UNFINISHED_STATUSES
        return d

    def _one(self, sql: str, args: tuple = ()) -> Optional[Dict[str, Any]]:
        rows = self._rows(sql, args)
        return rows[0] if rows else None

    # ---------- 读 ----------
    def counts(self) -> Dict[str, int]:
        out = {s: 0 for s in ALL_STATUSES}
        rows = self._rows(
            f"SELECT status, COUNT(*) AS n FROM {self.table} GROUP BY status")
        for r in rows:
            out[str(r.get("status") or "")] = int(r.get("n") or 0)
        out["unfinished"] = (out.get("queued", 0) + out.get("running", 0))
        out["total"] = sum(v for k, v in out.items()
                           if k not in ("unfinished", "total"))
        return out

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._one(f"SELECT * FROM {self.table} WHERE id = ?",
                            (str(task_id),))
        return self._row(row)

    def list_tasks(self, status: Any = None, limit: int = 200,
                   order: str = "desc", kind: Optional[str] = None,
                   exclude_kind: Optional[str] = None,
                   offset: int = 0,
                   after: Optional[tuple] = None) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 200), 2000))
        offset = max(0, int(offset or 0))
        direction = "ASC" if str(order).lower() == "asc" else "DESC"
        args: List[Any] = []
        clauses: List[str] = []
        if isinstance(status, (list, tuple, set)):
            vals = [str(s) for s in status]
            if not vals:
                return []
            clauses.append("status IN (" + ",".join("?" for _ in vals) + ")")
            args.extend(vals)
        elif status:
            clauses.append("status = ?")
            args.append(str(status))
        if kind:
            clauses.append("kind = ?")
            args.append(str(kind))
        if exclude_kind:
            clauses.append("kind <> ?")
            args.append(str(exclude_kind))
        if after is not None:
            c_created, c_id = after
            op = ">" if direction == "ASC" else "<"
            clauses.append(f"(created_at {op} ? OR (created_at = ? AND id {op} ?))")
            args.extend([c_created, c_created, str(c_id)])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._rows(
                f"SELECT * FROM {self.table}{where} "
                f"ORDER BY created_at {direction}, id {direction} LIMIT ? OFFSET ?",
                tuple(args) + (limit, offset))
        return [self._row(r) for r in rows]  # type: ignore[misc]

    def iter_tasks(self, status: Any = None, order: str = "asc",
                   kind: Optional[str] = None,
                   exclude_kind: Optional[str] = None,
                   page_size: int = 500):
        """按 (created_at, id) 游标分页遍历；遍历期间任务出队/改状态也不漏。"""
        size = max(1, min(int(page_size or 500), 2000))
        cursor: Optional[tuple] = None
        while True:
            rows = self.list_tasks(status=status, limit=size, order=order,
                                   kind=kind, exclude_kind=exclude_kind,
                                   after=cursor)
            if not rows:
                return
            for row in rows:
                yield row
            last = rows[-1]
            cursor = (last.get("created_at"), last.get("id"))
            if len(rows) < size:
                return

    def count_tasks(self, status: Any = None, kind: Optional[str] = None,
                    exclude_kind: Optional[str] = None) -> int:
        args: List[Any] = []
        clauses: List[str] = []
        if isinstance(status, (list, tuple, set)):
            vals = [str(s) for s in status]
            if not vals:
                return 0
            clauses.append("status IN (" + ",".join("?" for _ in vals) + ")")
            args.extend(vals)
        elif status:
            clauses.append("status = ?")
            args.append(str(status))
        if kind:
            clauses.append("kind = ?")
            args.append(str(kind))
        if exclude_kind:
            clauses.append("kind <> ?")
            args.append(str(exclude_kind))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            row = self._one(
                f"SELECT COUNT(*) AS n FROM {self.table}{where}", tuple(args))
        return int((row or {}).get("n") or 0)

    # ---------- 写 ----------
    def enqueue(self, *, capability: str, action: str,
                params: Optional[Dict[str, Any]] = None, agent_id: str = "",
                model_kind: str = "", source: str = "panel", kind: str = "dispatch",
                idempotency_key: str = "", round_id: str = "",
                max_attempts: Optional[int] = None,
                next_run_at: Optional[float] = None) -> tuple[Dict[str, Any], bool]:
        now = time.time()
        params = dict(params or {})
        key = str(idempotency_key or "").strip() or None
        attempts_max = int(max_attempts or self.cfg.get("max_attempts") or 3)
        task_id = "q_" + uuid.uuid4().hex[:16]
        with self._lock:
            if key:
                existing = self._one(
                    f"SELECT * FROM {self.table} WHERE idempotency_key = ?", (key,))
                if existing is not None:
                    return self._row(existing), False  # type: ignore[return-value]
            try:
                self._exec(
                    f"""INSERT INTO {self.table}
                        (id, capability, action, params, agent_id, model_kind, source,
                         kind, status, attempts, max_attempts, hub_task_id, result, error,
                         idempotency_key, hub_idem_key, lease_owner,
                         lease_expires_at, round_id, created_at, updated_at,
                         started_at, finished_at, next_run_at)
                        VALUES (?,?,?,?,?,?,?,?,'queued',0,?,'',NULL,NULL,?,'','',NULL,?,?,?,NULL,
                                NULL,?)""",
                    (task_id, str(capability), str(action),
                     json.dumps(params, ensure_ascii=False, default=str),
                     str(agent_id or ""), str(model_kind or ""), str(source or "panel"),
                     str(kind or "dispatch"),
                     attempts_max, key, str(round_id or ""), now, now, next_run_at),
                    commit=True)
            except Exception:
                row = self._one(
                    f"SELECT * FROM {self.table} WHERE idempotency_key = ?", (key,))
                if row is not None:
                    return self._row(row), False  # type: ignore[return-value]
                raise
            row = self._one(f"SELECT * FROM {self.table} WHERE id = ?", (task_id,))
        return self._row(row), True  # type: ignore[return-value]

    def claim(self, task_id: str, owner: str = "",
              lease_seconds: float = 0.0,
              agent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """原子认领：只有 still queued 的任务能被置为 running。

        同时记录认领者与租约到期时间，后续 heartbeat/finish 可做所有权校验。
        """
        now = time.time()
        lease_until = now + float(lease_seconds) if lease_seconds and lease_seconds > 0 else None
        with self._lock:
            sets = ["status='running'", "attempts=attempts+1",
                    "started_at=?", "updated_at=?", "next_run_at=NULL",
                    "lease_owner=?", "lease_expires_at=?"]
            args: List[Any] = [now, now, str(owner or ""), lease_until]
            if agent_id is not None:
                sets.append("agent_id=?")
                args.append(str(agent_id or ""))
            args.append(str(task_id))
            cur = self._exec(
                f"""UPDATE {self.table}
                    SET {", ".join(sets)}
                    WHERE id=? AND status='queued'""",
                tuple(args), commit=True)
            changed = int(getattr(cur, "rowcount", 0) or 0)
            try:
                cur.close()
            except Exception:  # pragma: no cover
                pass
            if changed != 1:
                return None
            row = self._one(f"SELECT * FROM {self.table} WHERE id = ?",
                            (str(task_id),))
        return self._row(row)

    def heartbeat(self, task_id: str, owner: str,
                  lease_seconds: float = 60.0) -> bool:
        """续租：只有当前 running 且仍在持有租约的认领者可以延长。"""
        now = time.time()
        expire = now + max(1.0, float(lease_seconds or 60.0))
        with self._lock:
            cur = self._exec(
                f"""UPDATE {self.table}
                    SET lease_expires_at=?, updated_at=?
                    WHERE id=? AND status='running' AND lease_owner=?""",
                (expire, now, str(task_id), str(owner or "")), commit=True)
            changed = int(getattr(cur, "rowcount", 0) or 0)
            try:
                cur.close()
            except Exception:  # pragma: no cover
                pass
        return changed == 1

    def _update_rows(self, task_id: str, fields: Dict[str, Any],
                     where: str = "", where_args: tuple = ())             -> Optional[Dict[str, Any]]:
        sets: List[str] = []
        args: List[Any] = []
        for key, value in fields.items():
            if key not in _UPDATABLE:
                raise TaskQueueError(f"任务库字段不可更新：{key!r}")
            if key in ("params", "result") and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, default=str) \
                    if value is not None else None
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return self.get(task_id)
        args.append(str(task_id))
        with self._lock:
            cur = self._exec(
                f"UPDATE {self.table} SET " + ", ".join(sets) +
                " WHERE id = ?" + where,
                tuple(args) + tuple(where_args), commit=True)
            changed = int(getattr(cur, "rowcount", 0) or 0)
            try:
                cur.close()
            except Exception:  # pragma: no cover
                pass
            if changed != 1:
                return None
            row = self._one(f"SELECT * FROM {self.table} WHERE id = ?",
                            (str(task_id),))
        return self._row(row)

    def update(self, task_id: str, **fields) -> Optional[Dict[str, Any]]:
        return self._update_rows(task_id, fields)

    def update_if(self, task_id: str, *, expected_status: Any = None,
                  expected_owner: Optional[str] = None,
                  lease_expired_before: Optional[float] = None,
                  **fields) -> Optional[Dict[str, Any]]:
        """带状态/认领者/租约条件的更新（CAS）；条件不满足返回 None。"""
        fields.setdefault("updated_at", time.time())
        conds: List[str] = []
        args: List[Any] = []
        if expected_status is not None:
            vals = ([str(v) for v in expected_status]
                    if isinstance(expected_status, (list, tuple, set))
                    else [str(expected_status)])
            if not vals:
                return None
            conds.append("status IN (" + ",".join("?" for _ in vals) + ")")
            args.extend(vals)
        if expected_owner is not None:
            conds.append("lease_owner = ?")
            args.append(str(expected_owner or ""))
        if lease_expired_before is not None:
            conds.append("(lease_expires_at IS NULL OR lease_expires_at < ?)")
            args.append(float(lease_expired_before))
        where = (" AND " + " AND ".join(conds)) if conds else ""
        return self._update_rows(task_id, fields, where=where,
                                 where_args=tuple(args))

    def finish(self, task_id: str, status: str, result: Any = None,
               error: str = "", *, expected_status: Any = None,
               expected_owner: Optional[str] = None,
               lease_expired_before: Optional[float] = None)             -> Optional[Dict[str, Any]]:
        if status not in TERMINAL_STATUSES:
            raise TaskQueueError(f"finish 只接受终态：{status!r}")
        now = time.time()
        return self.update_if(
            task_id, expected_status=expected_status,
            expected_owner=expected_owner,
            lease_expired_before=lease_expired_before,
            status=status, result=result, error=str(error or ""),
            finished_at=now, updated_at=now,
            lease_owner="", lease_expires_at=None)

    def requeue(self, task_id: str, error: str = "",
                next_run_at: Optional[float] = None, *,
                expected_status: Any = None,
                expected_owner: Optional[str] = None,
                lease_expired_before: Optional[float] = None,
                rotate_hub_key: bool = False,
                reset_attempts: bool = False) -> Optional[Dict[str, Any]]:
        """重新排队：清掉 Hub 任务号与租约，attempts 保留（由 max_attempts 兜底）。

        rotate_hub_key=True 用于任务已确认终态后的显式重试：清空上一轮
        Hub 幂等键，下次提交会生成新一代 key，避免 Hub 永远返回旧终态。
        """
        now = time.time()
        fields: Dict[str, Any] = dict(
            status="queued", hub_task_id="", started_at=None,
            finished_at=None, error=str(error or ""),
            lease_owner="", lease_expires_at=None,
            next_run_at=now if next_run_at is None else float(next_run_at),
            updated_at=now)
        if rotate_hub_key:
            fields["hub_idem_key"] = ""
        if reset_attempts:
            fields["attempts"] = 0
        return self.update_if(
            task_id, expected_status=expected_status,
            expected_owner=expected_owner,
            lease_expired_before=lease_expired_before, **fields)

    def cancel(self, task_id: str, error: str = "", *,
               expected_status: Any = None,
               expected_owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return self.finish(task_id, "canceled", error=error or "已取消",
                           expected_status=expected_status,
                           expected_owner=expected_owner)

    def purge_history(self, now: Optional[float] = None,
                      retention_days: int = 30) -> int:
        """只清理超过保留期的终态任务；queued/running 永不因保留期被删。"""
        days = int(retention_days or 0)
        if days <= 0:
            return 0
        cutoff = float(now if now is not None else time.time()) - days * 86400.0
        with self._lock:
            cur = self._exec(
                f"""DELETE FROM {self.table}
                    WHERE status IN ('succeeded','failed','canceled')
                      AND COALESCE(finished_at, updated_at, created_at) < ?""",
                (cutoff,), commit=True)
            deleted = int(getattr(cur, "rowcount", 0) or 0)
            try:
                cur.close()
            except Exception:  # pragma: no cover
                pass
        return deleted

    # ---------- 元数据（夜间巡检时间等） ----------
    def get_meta(self, key: str) -> str:
        with self._lock:
            row = self._one(
                f"SELECT meta_value FROM {self.meta_table} WHERE meta_key = ?",
                (str(key),))
        return str(row.get("meta_value") or "") if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            try:
                self._exec(
                    f"INSERT INTO {self.meta_table} (meta_key, meta_value) VALUES (?, ?) "
                    "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)"
                    if self.backend == "mysql" else
                    f"INSERT INTO {self.meta_table} (meta_key, meta_value) VALUES (?, ?) "
                    "ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value",
                    (str(key), str(value)), commit=True)
            except Exception:
                # 老版本 SQLite 没有 UPSERT：退化为先删后插
                self._exec(f"DELETE FROM {self.meta_table} WHERE meta_key = ?",
                           (str(key),), commit=True)
                self._exec(
                    f"INSERT INTO {self.meta_table} (meta_key, meta_value) VALUES (?, ?)",
                    (str(key), str(value)), commit=True)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except Exception:  # pragma: no cover
                pass


class QueueWorker:
    """后台 tick 线程：面板起服务时启动，负责把任务库里的任务提交给 Hub。"""

    def __init__(self, tick: Callable[[], Any], interval: float = 2.0,
                 name: str = "panel-task-queue"):
        self._tick = tick
        self.interval = max(0.05, float(interval or 2.0))
        self.name = name
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._error = ""

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def error(self) -> str:
        return self._error

    def start(self) -> None:
        if self.alive:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 5.0) -> bool:
        """请求停止并等待退出；仍未退出时保留线程引用，避免丢失后在跑任务重叠。"""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        if thread is not None and thread.is_alive():
            return False
        self._thread = None
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self._tick()
                self._error = ""
            except Exception as e:  # noqa: BLE001
                self._error = f"{type(e).__name__}: {e}"
            self._wake.wait(self.interval)
