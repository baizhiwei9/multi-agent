"""DBManager：全平台唯一的数据库读写入口。

为什么不让每个 Agent 直连库
--------------------------
- 只有一个写入口，schema/事务/审计集中，不会出现"各写各的"；
- Agent 不持有 DB 路径/账号，权限只到 `db/*` 这组动作；
- 换库（SQLite → Postgres）只改 DBManager，Agent 无感。

存储模型
--------
- `docs(collection, key, value)`：按 key 的文档表（平衡表、估算结果、报告索引）；
- `streams(stream, seq, payload)`：只追加的事件流（新闻、修正事件、审计）；
- `schemas(collection, columns)`：集合的字段登记（第一次写入自动登记）。

动作（capability = "db"）
------------------------
write / read / list / delete / append / tail / register_schema / collections / stats

存储接入（AK-DBman / AKDB）
--------------------------
连接、PRAGMA 调参、读写锁与事务都交给 AK-DBman（包名 ``ak_dbman``，默认引擎 SQLite）：

- 连接由 ``create_engine(dsn).connect()`` 给，不再自己 ``sqlite3.connect``；
- 默认 DSN ``sqlite:///<原库路径>``（``:memory:`` 仍是内存库），可用环境变量
  ``MULTI_AGENT_DB_DSN`` 覆盖；
- 写事务 = 进程内读写锁 + 跨进程文件锁（``ak_dbman.table_lock``）+ ``BEGIN IMMEDIATE``
  （``engine.begin(conn, write=True)``），提交/回滚同样由引擎层给。
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from . import akdb
from .client import HubClient, HubError

#: 跨进程写锁的「表域」：AK-DBman 用它派生锁文件 ``<库文件>.db.lock``
_LOCK_SCOPE = "db"
#: 等文件锁的秒数（沿用原 FileLock 的 10s）
_LOCK_TIMEOUT = 10.0

_DDL = """
CREATE TABLE IF NOT EXISTS docs (
    collection TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (collection, key)
);
CREATE TABLE IF NOT EXISTS streams (
    stream TEXT NOT NULL,
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_streams_stream ON streams(stream, seq);
CREATE TABLE IF NOT EXISTS schemas (
    collection TEXT PRIMARY KEY,
    columns TEXT NOT NULL,
    registered REAL NOT NULL
);
"""



class RWLock:
    """读写锁（写优先）——互斥/排队/超时交给 AK-DBman，本类只补统计。

    为什么 DBManager 需要它
    ----------------------
    多个 Agent 会同时打到一个 DBManager 上：有的读（E 出报告要读平衡表）、
    有的写（A 建表、B 塞新闻、Q 写判定）。如果只用一把互斥锁：

        读 → 阻塞 → 读          ← 纯读之间也排队，白白串行
        写 → 阻塞 → 读/写

    读写锁允许**多读并行**，只在有写的时候独占；写优先：有写者等待时，新来的
    读者要让路，否则高频读会把写饿死。

    为什么还留着这一层
    ------------------
    真正的互斥直接用 ``ak_dbman.lock.RWLock``（同为写优先、多读并行、超时抛
    ``ak_dbman.LockTimeout``（继承 ``TimeoutError``），语义等价）。本类只围着它
    加计数器：``db/lock_stats`` 要报「读过几次/写过几次/峰值并发读者」，这是排障
    口径，AK-DBman 的锁不带。

    注意（很重要）：这里的 `read()` 只保证"读者之间不互斥"，真正让读能并行的
    前提是**每个线程用自己的连接**（见 DBManager._current）。
    """

    #: 判定「等过锁」的阈值（秒）：只是统计口径，不影响加锁行为
    _WAIT_EPS = 0.001

    def __init__(self) -> None:
        self._inner = akdb.ak_dbman().RWLock()
        self._stats_lock = threading.Lock()
        self._readers = 0
        self.stats = {"read_acquired": 0, "write_acquired": 0,
                      "read_waits": 0, "write_waits": 0,
                      "max_concurrent_readers": 0}

    # 兼容手工占锁的排查写法（`rw._writer = True` 后再验证会不会等）
    @property
    def _writer(self) -> bool:
        return bool(getattr(self._inner, "_writer", False))

    @_writer.setter
    def _writer(self, value: bool) -> None:
        self._inner._writer = bool(value)

    @contextmanager
    def read(self, timeout: Optional[float] = None):
        started = time.monotonic()
        with self._inner.read(timeout):
            waited = time.monotonic() - started >= self._WAIT_EPS
            with self._stats_lock:
                self._readers += 1
                self.stats["read_acquired"] += 1
                if waited:
                    self.stats["read_waits"] += 1
                self.stats["max_concurrent_readers"] = max(
                    self.stats["max_concurrent_readers"], self._readers)
            try:
                yield self
            finally:
                with self._stats_lock:
                    self._readers -= 1

    @contextmanager
    def write(self, timeout: Optional[float] = None):
        started = time.monotonic()
        with self._inner.write(timeout):
            with self._stats_lock:
                self.stats["write_acquired"] += 1
                if time.monotonic() - started >= self._WAIT_EPS:
                    self.stats["write_waits"] += 1
            try:
                yield self
            finally:
                pass

    def snapshot(self) -> Dict[str, Any]:
        with self._stats_lock:
            out = {**self.stats, "readers_now": self._readers,
                   "writer_now": self._writer,
                   "waiting_writers": int(getattr(self._inner, "_waiting", 0))}
        return out


class DBManager:
    ACTIONS = ("write", "read", "list", "delete", "append", "tail",
               "register_schema", "collections", "stats", "lock_stats")

    def __init__(self, path: str = "data.db", *, dsn: Optional[str] = None):
        self.path = path
        # ★ 库地址：默认 sqlite:///<原库路径>，可用 MULTI_AGENT_DB_DSN 覆盖
        self.dsn = akdb.dsn_for(path, akdb.ENV_DB, override=dsn)
        self._engine = akdb.engine_for(path, akdb.ENV_DB, override=dsn)
        self._dsn = akdb.ak_dbman().parse_dsn(self.dsn)
        # ★ `:memory:` 的每条连接是**各自独立的内存库**，线程本地连接化之后会
        #   互相看不见表 → 内存库只用**一条共享连接**（读写都拿写锁）。
        self._is_memory = self._dsn.is_memory
        # ★ 读写锁：多读并行，写独占（写优先防饿死）；互斥由 AK-DBman 提供
        self._rw = RWLock()
        # 兼容旧代码：_lock 现在只是"跨线程串行化建连/建表"用，不再当读写锁用
        self._lock = threading.RLock()
        # ★ 每线程一条连接：单连接上并发读是未定义行为，
        #   只有"每线程独立连接 + WAL"才能真正多读并行。
        self._local = threading.local()
        self._all_conns: List[Any] = []
        self._conns_lock = threading.RLock()
        self._mem_conn: Any = None

        if self._is_memory:
            # 内存库只有一条连接：所有线程共用，靠写锁串行化
            self._mem_conn = self._conns_connect()
        main = self._mem_conn or self._connect()
        with self._lock:
            main.executescript(_DDL)
        # 对外仍暴露 _conn（清理逻辑等会用到），指向主线程连接
        self._conn = main

    def _conns_connect(self) -> Any:
        """新建一条连接（AK-DBman 负责 PRAGMA / WAL / busy_timeout / Row 工厂）。"""
        conn = self._engine.connect(autocommit=True)
        with self._conns_lock:
            self._all_conns.append(conn)
        return conn

    def _connect(self) -> Any:
        """取本线程的连接；没有就建一条（WAL 下多连接并发读没问题）。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None and not getattr(self._local, "closed", False):
            return conn
        conn = self._conns_connect()
        self._local.conn = conn
        self._local.closed = False
        return conn

    @property
    def _current(self) -> Any:
        """当前线程应使用的连接（内存库为全共享的那一条）。"""
        if self._is_memory:
            return self._mem_conn
        return getattr(self._local, "conn", None) or self._connect()

    @contextmanager
    def _file_guard(self, write: bool = True):
        """跨进程锁：文件库交给 AK-DBman 的 ``table_lock``（flock），内存库没有。

        锁文件名由 AK-DBman 派生：``<库文件>.db.lock``（旧版是 ``<库文件>.lock``；
        只影响锁文件，库文件路径不变）。
        """
        if self._is_memory:
            yield
            return
        with akdb.ak_dbman().table_lock(self._dsn, _LOCK_SCOPE, write=write,
                                         timeout=_LOCK_TIMEOUT):
            yield

    @contextmanager
    def _read(self):
        """读：读写锁的读侧（多读并行）+ 本线程连接。

        内存库只有一条连接，单连接上并发读是未定义行为 → 读也拿写锁串行。
        """
        guard = self._rw.write() if self._is_memory else self._rw.read()
        with guard:
            yield self._current

    @contextmanager
    def _write_tx(self):
        """写事务：写锁（进程内独占）+ 文件锁（跨进程）+ BEGIN IMMEDIATE。

        三层锁各管一段，缺一不可（锁与事务均来自 AK-DBman）：
          · RWLock.write()                 —— 同进程内多线程（写独占、读者让路）
          · ak_dbman.table_lock（flock）   —— 多进程/多 DBManager 实例写同一文件
          · engine.begin(conn, write=True) —— 给 SQLite 发 BEGIN IMMEDIATE
        """
        with self._rw.write():
            conn = self._current
            with self._file_guard(write=True):
                try:
                    self._engine.begin(conn, write=True)
                    yield conn
                    self._engine.commit(conn)
                except BaseException:
                    self._engine.rollback(conn)
                    raise

    # ---------- 挂到 Agent ----------
    def attach(self, runtime) -> None:
        runtime.add_handler("db", "write", lambda p, c: self.write(**p))
        runtime.add_handler("db", "read", lambda p, c: self.read(**p))
        runtime.add_handler("db", "list", lambda p, c: self.list(**p))
        runtime.add_handler("db", "delete", lambda p, c: self.delete(**p))
        runtime.add_handler("db", "append", lambda p, c: self.append(**p))
        runtime.add_handler("db", "tail", lambda p, c: self.tail(**p))
        runtime.add_handler("db", "register_schema", lambda p, c: self.register_schema(**p))
        runtime.add_handler("db", "collections", lambda p, c: self.collections())
        runtime.add_handler("db", "stats", lambda p, c: self.stats())
        runtime.add_handler("db", "lock_stats", lambda p, c: self.lock_stats())

    # ---------- 文档 ----------
    def write(self, collection: str, key: str, value: Any,
              merge: bool = False) -> Dict[str, Any]:
        collection, key = _req_str(collection, "collection"), _req_str(key, "key")
        now = time.time()
        with self._write_tx() as conn:
            if merge:
                row = conn.execute(
                    "SELECT value FROM docs WHERE collection=? AND key=?", (collection, key)
                ).fetchone()
                if row:
                    base = json.loads(row["value"])
                    if not isinstance(base, dict) or not isinstance(value, dict):
                        raise ValueError("merge=True 只支持对象与对象合并")
                    value = {**base, **value}
            conn.execute(
                "INSERT INTO docs(collection,key,value,updated) VALUES(?,?,?,?) "
                "ON CONFLICT(collection,key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                (collection, key, json.dumps(value, ensure_ascii=False), now),
            )
            _register_schema_locked(conn, collection, value)
        return {"collection": collection, "key": key, "updated": now}

    def read(self, collection: str, key: str) -> Dict[str, Any]:
        collection, key = _req_str(collection, "collection"), _req_str(key, "key")
        with self._read() as conn:
            row = conn.execute(
                "SELECT value, updated FROM docs WHERE collection=? AND key=?", (collection, key)
            ).fetchone()
        if not row:
            return {"collection": collection, "key": key, "found": False, "value": None}
        return {"collection": collection, "key": key, "found": True,
                "value": json.loads(row["value"]), "updated": row["updated"]}

    def list(self, collection: str, prefix: str = "", limit: int = 100) -> Dict[str, Any]:
        collection = _req_str(collection, "collection")
        limit = max(1, min(int(limit), 1000))
        sql = "SELECT key, value, updated FROM docs WHERE collection=?"
        args: List[Any] = [collection]
        if prefix:
            sql += " AND key LIKE ?"
            args.append(prefix + "%")
        sql += " ORDER BY key LIMIT ?"
        args.append(limit)
        with self._read() as conn:
            rows = conn.execute(sql, args).fetchall()
        return {"collection": collection,
                "items": [{"key": r["key"], "value": json.loads(r["value"]),
                           "updated": r["updated"]} for r in rows]}

    def delete(self, collection: str, key: str) -> Dict[str, Any]:
        collection, key = _req_str(collection, "collection"), _req_str(key, "key")
        with self._write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM docs WHERE collection=? AND key=?", (collection, key))
        return {"deleted": cur.rowcount, "collection": collection, "key": key}

    # ---------- 事件流 ----------
    def append(self, stream: str, payload: Any) -> Dict[str, Any]:
        stream = _req_str(stream, "stream")
        now = time.time()
        with self._write_tx() as conn:
            cur = conn.execute(
                "INSERT INTO streams(stream,payload,created) VALUES(?,?,?)",
                (stream, json.dumps(payload, ensure_ascii=False), now))
            seq = cur.lastrowid
        return {"stream": stream, "seq": seq, "created": now}

    def tail(self, stream: str, limit: int = 50, after: int = 0) -> Dict[str, Any]:
        stream = _req_str(stream, "stream")
        limit = max(1, min(int(limit), 1000))
        with self._read() as conn:
            rows = conn.execute(
                "SELECT seq, payload, created FROM streams WHERE stream=? AND seq>? "
                "ORDER BY seq DESC LIMIT ?", (stream, int(after), limit)
            ).fetchall()
        items = [{"seq": r["seq"], "payload": json.loads(r["payload"]),
                  "created": r["created"]} for r in reversed(rows)]
        return {"stream": stream, "items": items}

    # ---------- schema / 统计 ----------
    def register_schema(self, collection: str, columns: List[str]) -> Dict[str, Any]:
        collection = _req_str(collection, "collection")
        if not isinstance(columns, list) or not columns:
            raise ValueError("columns 必须是非空数组")
        now = time.time()
        with self._write_tx() as conn:
            conn.execute(
                "INSERT INTO schemas(collection,columns,registered) VALUES(?,?,?) "
                "ON CONFLICT(collection) DO UPDATE SET columns=excluded.columns",
                (collection, json.dumps([str(c) for c in columns], ensure_ascii=False), now))
        return {"collection": collection, "columns": columns}

    def collections(self) -> Dict[str, Any]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT collection, COUNT(*) n FROM docs GROUP BY collection ORDER BY collection"
            ).fetchall()
            schemas = conn.execute(
                "SELECT collection, columns FROM schemas ORDER BY collection").fetchall()
        return {"collections": [{"name": r["collection"], "docs": r["n"]} for r in rows],
                "schemas": {r["collection"]: json.loads(r["columns"]) for r in schemas}}

    def stats(self) -> Dict[str, Any]:
        with self._read() as conn:
            docs = conn.execute("SELECT COUNT(*) n FROM docs").fetchone()["n"]
            streams = conn.execute("SELECT COUNT(*) n FROM streams").fetchone()["n"]
        return {"docs": docs, "streams": streams, "path": self.path}

    # 兼容旧调用名（内部实现已移到模块级函数）
    def _register_schema_locked(self, collection: str, value: Any) -> None:
        _register_schema_locked(self._current, collection, value)

    def vacuum(self) -> None:
        """VACUUM：要独占，但不包在事务里（SQLite 不允许事务内 VACUUM）。

        清理策略（db_policies）需要它，且必须走同一把写锁 + 文件锁，
        否则会打断别的线程正在写的事务。
        """
        with self._rw.write():
            conn = self._current
            with self._file_guard(write=True):
                conn.execute("VACUUM")

    def lock_stats(self) -> Dict[str, Any]:
        """锁的实时统计（排查"是不是锁导致的慢"时用）。"""
        return {"rw": self._rw.snapshot(),
                "connections": len(self._all_conns),
                "file_lock": not self._is_memory,
                "path": self.path,
                "dsn": str(self._dsn)}

    def close(self) -> None:
        with self._conns_lock:
            for c in self._all_conns:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
            self._all_conns.clear()
        try:
            self._local.conn = None
            self._local.closed = True
        except Exception:  # noqa: BLE001
            pass


class DBClient:
    """Agent 侧的 DB 客户端：所有读写都变成 `db/*` 任务，不直连库。"""

    def __init__(self, hub_url: str, token: Optional[str] = None, timeout: float = 30):
        self.client = HubClient(hub_url, token=token)
        self.timeout = timeout

    def _call(self, action: str, params: Dict[str, Any]) -> Any:
        task = self.client.submit("db", action, params, wait=True, timeout_s=self.timeout)
        if task["state"] != "succeeded":
            raise HubError(f"db/{action} 失败：{task.get('error')}")
        return task.get("result")

    def write(self, collection: str, key: str, value: Any, merge: bool = False) -> Any:
        return self._call("write", {"collection": collection, "key": key,
                                    "value": value, "merge": merge})

    def read(self, collection: str, key: str) -> Any:
        return self._call("read", {"collection": collection, "key": key})

    def list(self, collection: str, prefix: str = "", limit: int = 100) -> Any:
        return self._call("list", {"collection": collection, "prefix": prefix, "limit": limit})

    def delete(self, collection: str, key: str) -> Any:
        return self._call("delete", {"collection": collection, "key": key})

    def append(self, stream: str, payload: Any) -> Any:
        return self._call("append", {"stream": stream, "payload": payload})

    def tail(self, stream: str, limit: int = 50, after: int = 0) -> Any:
        return self._call("tail", {"stream": stream, "limit": limit, "after": after})

    def register_schema(self, collection: str, columns: List[str]) -> Any:
        return self._call("register_schema", {"collection": collection, "columns": columns})

    def collections(self) -> Any:
        return self._call("collections", {})

    def stats(self) -> Any:
        return self._call("stats", {})

    def lock_stats(self) -> Any:
        """实时锁状态：在读读者数、等待写者数、文件锁是否持有。

        与 `DBManager.ACTIONS` 一一对应，避免客户端要绕过 DBClient
        去手写 `HubClient.submit("db", "lock_stats", ...)`。
        """
        return self._call("lock_stats", {})


def _register_schema_locked(conn: Any, collection: str,
                            value: Any) -> None:
    """第一次写入时登记字段（同集合只登记一次）。必须传入当前线程连接。"""
    if not isinstance(value, dict):
        return
    row = conn.execute(
        "SELECT columns FROM schemas WHERE collection=?", (collection,)).fetchone()
    if row:
        return
    conn.execute(
        "INSERT OR IGNORE INTO schemas(collection,columns,registered) VALUES(?,?,?)",
        (collection, json.dumps(sorted(value.keys()), ensure_ascii=False), time.time()))


def _req_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value.strip()