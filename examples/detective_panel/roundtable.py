"""圆桌台账：DSH 里一个 Agent 扮一个角色，靠这张公共桌子互相看见发言。

为什么不用 `debate/run`：debate 是「一个进程内跑完一局」；DSH 是 N 个 Agent 各自
跑、轮流发言。两者都需要同一份 transcript——谁说了什么、说到第几轮、下一句该谁。
这张桌子只存**对话内容**，和任务库（`store.py`）分开。

三条 tool，都挂在 `roundtable` 这个 capability 上：

    post   {topic, role, text, round?, stance?}  → 追加一条发言，返回序号
    read   {topic, since?, limit?}               → 按顺序读发言（since 用返回的 next_since）
    state  {topic, roles?}                       → 当前轮次 / 已发言 / 待发言

存储：SQLite，路径 `PANEL_TABLE_DB`，默认本目录 `panel_roundtable.db`。
角色校验：MCP server 带 `--role` 时会把白名单注入 `_server_roles`；`post` 的 role
必须是其中之一，否则直接报错——否则一个 Agent 能替对手发言，辩论就没有意义了。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ak_dbman import create_engine

HERE = Path(__file__).resolve().parent
#: 库地址覆盖变量（不设就用本目录下的 SQLite 文件）
DSN_ENV = "PANEL_TABLE_DSN"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS table_speech (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    role TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 1,
    stance TEXT,
    text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_table_topic ON table_speech(topic, id);
"""


def db_path() -> str:
    return os.environ.get("PANEL_TABLE_DB") or str(HERE / "panel_roundtable.db")


def _conn() -> Any:
    path = db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # 连接由 AK-DBman（默认引擎 SQLite）给；换库只改环境变量 PANEL_TABLE_DSN
    dsn = os.environ.get(DSN_ENV) or ("sqlite:///:memory:" if path == ":memory:"
                                     else "sqlite:///" + os.path.abspath(path))
    conn = create_engine(dsn).connect()
    conn.executescript(_SCHEMA)
    return conn


def _scope(params: Dict[str, Any]) -> str:
    topic = str(params.get("topic") or "").strip()
    if not topic:
        raise ValueError("缺 topic：同一张桌子按议题隔离，没议题就分不清是哪一局")
    return topic


def _check_role(role: str, params: Dict[str, Any]) -> None:
    allowed = params.get("_server_roles") or []
    if allowed and role not in allowed:
        raise ValueError(
            f"角色 {role} 不在本 MCP server 的白名单里（{', '.join(map(str, allowed))}）："
            "每个 Agent 只能用自己的角色发言")


def _row(r: Any) -> Dict[str, Any]:
    return {"seq": int(r["id"]), "role": r["role"], "round": int(r["round"]),
            "stance": r["stance"] or "", "text": r["text"], "at": r["ts"]}


def post(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """追加一条发言。同一角色同一轮重复贴会被当成「补充」，各自保留序号。"""
    topic = _scope(params)
    role = str(params.get("role") or "").strip()
    if not role:
        # MCP 侧挂了 `--role <自己> --role roundtable`：只剩一个自有角色时直接用它，
        # 省得每个 Agent 都要在参数里重复自己是谁；有两个以上就要求显式写，绝不猜。
        own = [str(r) for r in (params.get("_server_roles") or []) if str(r) != "roundtable"]
        if len(own) == 1:
            role = own[0]
        else:
            raise ValueError("缺 role：圆桌上每条发言必须署名"
                             "（MCP server 只挂一个自有角色时可省略）")
    _check_role(role, params)
    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("缺 text：空发言不记")
    conn = _conn()
    try:
        cur = conn.execute("SELECT COALESCE(MAX(round), 0) AS r FROM table_speech WHERE topic=?",
                           (topic,))
        latest = int(cur.fetchone()["r"] or 0)
        rnd = int(params.get("round") or latest or 1)
        stance = str(params.get("stance") or "").strip() or None
        now = time.time()
        c = conn.execute(
            "INSERT INTO table_speech (topic, role, round, stance, text, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)", (topic, role, rnd, stance, text, now))
        conn.commit()
        return {"seq": int(c.lastrowid), "topic": topic, "role": role,
                "round": rnd, "at": now}
    finally:
        conn.close()


def read(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按序号升序读发言；`since` 传上次的 `next_since`，只拿新增。"""
    topic = _scope(params)
    since = max(0, int(params.get("since") or 0))
    limit = max(1, min(int(params.get("limit") or 50), 200))
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM table_speech WHERE topic=? AND id>? ORDER BY id LIMIT ?",
            (topic, since, limit)).fetchall()
        total = conn.execute("SELECT COUNT(*) AS n FROM table_speech WHERE topic=?",
                             (topic,)).fetchone()["n"]
        items = [_row(r) for r in rows]
        return {"topic": topic, "items": items, "count": len(items),
                "next_since": items[-1]["seq"] if items else since,
                "total": int(total)}
    finally:
        conn.close()


def state(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """当前轮次 + 本轮谁说过 + 按给定角色清单算还差谁。"""
    topic = _scope(params)
    roles = [str(r) for r in (params.get("roles") or []) if str(r).strip()]
    conn = _conn()
    try:
        latest = conn.execute(
            "SELECT COALESCE(MAX(round), 0) AS r FROM table_speech WHERE topic=?",
            (topic,)).fetchone()["r"]
        rnd = int(latest or 0)
        spoken: List[str] = []
        if rnd:
            rows = conn.execute(
                "SELECT DISTINCT role FROM table_speech WHERE topic=? AND round=? ORDER BY id",
                (topic, rnd)).fetchall()
            spoken = [r["role"] for r in rows]
        total = conn.execute("SELECT COUNT(*) AS n FROM table_speech WHERE topic=?",
                             (topic,)).fetchone()["n"]
        pending = [r for r in roles if r not in spoken]
        return {"topic": topic, "round": rnd, "spoken": spoken, "pending": pending,
                "total": int(total), "next": (pending[0] if pending else "")}
    finally:
        conn.close()