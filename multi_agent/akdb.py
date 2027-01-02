"""akdb.py — 本仓的数据库接入点：统一走 AK-DBman（AKDB，包名 ``ak_dbman``）。

为什么有这一层
--------------
以前每个模块各自 ``sqlite3.connect(...)``，PRAGMA、超时、文件锁、建表全各写一遍。
现在连接（含 PRAGMA 调参 / WAL / busy_timeout）、读写锁与事务都交给 AK-DBman，
**它的默认引擎就是 SQLite**：

    create_engine("sqlite:///数据/库.db")      # 默认：还是原来那个库文件
    create_engine("mysql://user:pw@host/db")   # 换库只改这一条串，业务代码不动

约定
----
* **默认 DSN 由原库路径推出**（``sqlite:////abs/path.db``），库文件路径与表结构都不变；
  ``:memory:`` 仍是内存库；
* **每个库一个环境变量**（``ENV_*``）可覆盖 DSN，互不牵连 —— 一个库换后端不会把
  别的库带歪；没有覆盖时一律落回原来的 SQLite 文件；
* **只读打开外部库**（DataHub 等）用 ``read_only=True``：AK-DBman 走 ``mode=ro`` +
  ``PRAGMA query_only``，连打开的机会都不给写。

注意
----
本仓的建表 DDL 仍是 SQLite 方言（``AUTOINCREMENT`` / ``REAL`` 等），所以「把 DSN
指到 MySQL」还需要先做表结构迁移；这一层只保证**取连接/加锁/开事务**的口径统一，
不再散落 ``sqlite3.connect``。
"""
from __future__ import annotations

import os
from typing import Any, Optional


def ak_dbman():
    """延迟导入 AK-DBman（包名 ``ak_dbman``）。

    延迟是为了让「不碰库的代码路径」（如 ``python examples/.../run_demo.py --help``）
    不因机器上没装这个包而直接起不来；真到开库时缺依赖，报错要能直接指向装法。
    """
    try:
        import ak_dbman as _mod
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise RuntimeError(
            "本仓的数据库接入依赖 AK-DBman：python -m pip install 'ak-dbman>=0.2.0'") from exc
    return _mod


def create_engine(dsn: str, **options: Any):
    """按 DSN 建引擎（默认引擎就是 SQLite）。"""
    return ak_dbman().create_engine(dsn, **options)


#: 各库的 DSN 覆盖变量（没设就用默认的 ``sqlite:///<原库路径>``）
ENV_DB = "MULTI_AGENT_DB_DSN"                 # dbmanager（docs / streams / schemas）
ENV_TASK = "MULTI_AGENT_TASK_DSN"             # store.TaskStore（任务状态机）
ENV_PANEL_CLAIM = "MULTI_AGENT_PANEL_CLAIM_DSN"   # role_broker（角色占用 / 发言）
ENV_TASKQUEUE = "MULTI_AGENT_TASKQUEUE_DSN"   # panel.taskqueue（面板任务库）
ENV_COST = "MULTI_AGENT_COST_DSN"             # data_app 的 LLM 费用账本
ENV_RUNS = "MULTI_AGENT_RUNS_DSN"             # data_app 的 run 登记
ENV_MEMORY = "MULTI_AGENT_MEMORY_DSN"         # integrations.memory（决策记忆）
ENV_MARKET = "MULTI_AGENT_MARKET_DSN"         # integrations.market_data（只读外部库）

MEMORY_DSN = "sqlite:///:memory:"


def default_dsn(path: Optional[str]) -> str:
    """由库路径推出默认 DSN：``sqlite:///<绝对路径>``；``:memory:`` 原样保留。"""
    text = "" if path is None else str(path).strip()
    if text in ("", ":memory:", MEMORY_DSN, "memory://"):
        return MEMORY_DSN
    return "sqlite:///" + os.path.abspath(os.path.expanduser(text))


def dsn_for(path: Optional[str], env: Optional[str] = None,
            override: Optional[str] = None) -> str:
    """取某个库的 DSN：显式 override > 环境变量 > 由路径推出的默认值。"""
    explicit = (override or "").strip()
    if explicit:
        return explicit
    if env:
        from_env = (os.environ.get(env) or "").strip()
        if from_env:
            return from_env
    return default_dsn(path)


def engine_for(path: Optional[str], env: Optional[str] = None,
               override: Optional[str] = None, **options):
    """按库路径 / 覆盖变量建引擎（不连接；连接由调用方在读写时取）。"""
    return create_engine(dsn_for(path, env, override), **options)


def connect(path: Optional[str], env: Optional[str] = None, *,
            override: Optional[str] = None, read_only: bool = False,
            autocommit: bool = False):
    """打开一条连接（调用方负责 ``close()``）。

    ``read_only=True`` 用于外部只读库（DataHub 等）；权限不足/库不存在会直接抛错，
    不会静默建一个空库。
    """
    engine = engine_for(path, env, override)
    return engine.connect(read_only=read_only, autocommit=autocommit)


def connect_with_engine(path: Optional[str], env: Optional[str] = None, *,
                        override: Optional[str] = None, read_only: bool = False,
                        autocommit: bool = False):
    """同时返回 ``(engine, connection)``：需要 ``engine.begin/commit`` 时用。"""
    engine = engine_for(path, env, override)
    return engine, engine.connect(read_only=read_only, autocommit=autocommit)