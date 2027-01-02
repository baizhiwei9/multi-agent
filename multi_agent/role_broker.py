"""角色协调者（role broker）：DSH 多 Agent 场景下，由 MCP server 当「分角色的人」。

问题：`mcp-server --role` 的角色是启动时写死的，外层编排器（Harness）没法
「告诉」某个 sub agent 该扮谁，也没有角色占用/冲突控制。

这里补上：同一个 MCP server 里挂一组 `panel__*` 工具，sub agent 先领角色再发言：

    panel__roster  看有哪些角色、谁被领了、还剩哪些
    panel__claim   领一个（可指定 capability，也可让协调者按顺序分配）
    panel__speak   用领到的角色发言——发言照样由该角色在 Hub 上的 worker 执行，
                   协调者只负责「用谁的身份、发到哪张桌子」
    panel__read    读圆桌（按 seq 增量）
    panel__state   当前轮次 / 谁说过 / 还差谁
    panel__release 释放角色

角色占用与发言都落 SQLite（`PANEL_CLAIM_DB`，默认 `~/.cache/multi-agent/`），
所以多个 MCP server 进程共享同一份分配，不会两个人抢同一个席位。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import akdb

#: 一个角色有多个动作时，优先用能「说人话」的那个
_ACTION_PREFERENCE = ("argue", "brief", "speak", "review", "verdict")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS claim (
    role TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS speech (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    stance TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_speech_topic ON speech(topic, id);
"""


def default_db_path() -> str:
    return os.environ.get("PANEL_CLAIM_DB") or str(
        Path.home() / ".cache" / "multi-agent" / "panel_coordinator.db")


def tool_specs() -> List[Dict[str, Any]]:
    """挂给 MCP 客户端的 `panel__*` 工具表。"""
    schema = {"type": "object", "additionalProperties": True}
    return [
        {"name": "panel__roster", "inputSchema": schema,
         "description": "角色清单：每个角色的动作、是否已被领走、你已领到哪些"},
        {"name": "panel__claim", "inputSchema": schema,
         "description": "领一个角色（capability 可省；省了由协调者按顺序分配空闲角色）"},
        {"name": "panel__speak", "inputSchema": schema,
         "description": "用你领到的角色发言：topic 必填，其余参数透传给该角色（可带 transcript）"},
        {"name": "panel__read", "inputSchema": schema,
         "description": "读圆桌发言：topic + since（传上次的 next_since）/ limit"},
        {"name": "panel__state", "inputSchema": schema,
         "description": "当前轮次、本轮谁说过、还差谁（roles 传角色清单）"},
        {"name": "panel__release", "inputSchema": schema,
         "description": "释放角色（capability 可省=释放自己全部）"},
    ]


class RoleBroker:
    """一个 MCP server 内的角色协调者。多进程共享 SQLite 里的 claim / speech。"""

    def __init__(self, submit: Callable[..., Dict[str, Any]],
                 agents: Callable[[], List[Dict[str, Any]]],
                 *, owner: Optional[str] = None, db_path: Optional[str] = None,
                 timeout_s: float = 120,
                 allow: Optional[List[str]] = None) -> None:
        self._submit = submit                 # (capability, action, params, timeout) -> task
        self._agents = agents                 # () -> [{"roles": [...]}]
        self.owner = owner or f"client-{os.getpid()}"
        self.db_path = db_path or default_db_path()
        self.timeout_s = float(timeout_s)
        #: 角色池：非空时只允许领这些角色——一局讨论不该让人把 news/report 也领走
        self.allow = tuple(str(r) for r in (allow or []) if str(r).strip())

    # ---------- 存储 ----------
    def _conn(self) -> Any:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # 连接由 AK-DBman 给（默认 sqlite:///<原库路径>，可用 MULTI_AGENT_PANEL_CLAIM_DSN 覆盖）
        conn = akdb.connect(self.db_path, akdb.ENV_PANEL_CLAIM)
        conn.executescript(_SCHEMA)
        return conn

    def _claims(self) -> Dict[str, str]:
        conn = self._conn()
        try:
            return {r["role"]: r["owner"] for r in conn.execute("SELECT role, owner FROM claim")}
        finally:
            conn.close()

    # ---------- 角色 ----------
    def roles(self) -> List[Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for agent in self._agents() or []:
            for role in agent.get("roles") or []:
                name = str(role.get("name") or "")
                if not name or (self.allow and name not in self.allow):
                    continue
                item = out.setdefault(name, {"capability": name, "actions": [],
                                             "description": role.get("description") or ""})
                for action in role.get("actions") or []:
                    if action != "*" and action not in item["actions"]:
                        item["actions"].append(action)
        items = [out[k] for k in out]
        if self.allow:
            # 池给了顺序就按池顺序：协调者分配时「先分析师、再辩手、经理最后」
            order = {role: i for i, role in enumerate(self.allow)}
            items.sort(key=lambda r: order.get(r["capability"], len(order)))
        else:
            items.sort(key=lambda r: r["capability"])
        return items

    def roster(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        claims = self._claims()
        rows = [{**r, "claimed_by": claims.get(r["capability"])} for r in self.roles()]
        mine = [r["capability"] for r in rows if r["claimed_by"] == self.owner]
        free = [r["capability"] for r in rows if not r["claimed_by"]]
        return {"owner": self.owner, "roles": rows, "claimed": mine,
                "free": free, "total": len(rows)}

    def claim(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        want = str(params.get("capability") or params.get("role") or "").strip()
        roles = {r["capability"]: r for r in self.roles()}
        if not roles:
            raise ValueError("Hub 上还没有注册任何角色：worker 没起？")
        claims = self._claims()
        if want:
            if want not in roles:
                raise ValueError(f"没有这个角色：{want}；可用：{', '.join(sorted(roles))}")
            holder = claims.get(want)
            if holder and holder != self.owner:
                free = [r for r in sorted(roles) if r not in claims]
                raise ValueError(f"角色 {want} 已被 {holder} 领走；"
                                 f"可用空闲：{', '.join(free) or '无'}")
            role = want
        else:
            # 自动分配只挑「没人领」的：同一个人再调 claim 会领到下一个，
            # 否则一个 owner 会反复领到同一个角色，其他人永远领不到。
            role = next((r for r in sorted(roles) if claims.get(r) is None), "")
            if not role:
                raise ValueError("角色都领完了：先 panel__release，或显式指定 capability")
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO claim(role, owner, ts) VALUES(?,?,?) "
                "ON CONFLICT(role) DO UPDATE SET owner=excluded.owner, ts=excluded.ts",
                (role, self.owner, time.time()))
            conn.commit()
        finally:
            conn.close()
        info = roles[role]
        return {"capability": role, "owner": self.owner, "actions": info["actions"],
                "description": info["description"]}

    def release(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        role = str(params.get("capability") or params.get("role") or "").strip()
        conn = self._conn()
        try:
            if role:
                cur = conn.execute("DELETE FROM claim WHERE role=? AND owner=?",
                                   (role, self.owner))
                if not cur.rowcount:
                    raise ValueError(f"{role} 不是你领的（或不存在）")
                released = [role]
            else:
                released = [r["role"] for r in conn.execute(
                    "SELECT role FROM claim WHERE owner=?", (self.owner,))]
                conn.execute("DELETE FROM claim WHERE owner=?", (self.owner,))
            conn.commit()
        finally:
            conn.close()
        return {"released": released, "owner": self.owner}

    def _my_role(self) -> Dict[str, Any]:
        mine = [r for r, o in self._claims().items() if o == self.owner]
        if not mine:
            raise ValueError("还没领角色：先调 panel__claim（可指定 capability）")
        if len(mine) > 1:
            raise ValueError(f"你领了多个角色（{', '.join(sorted(mine))}）："
                             "speak 时用 capability 指定用哪个")
        role = mine[0]
        info = next((r for r in self.roles() if r["capability"] == role), None)
        if info is None:
            raise ValueError(f"角色 {role} 已不在 Hub 上：worker 掉线了？")
        return info

    # ---------- 发言 ----------
    def _pick_action(self, actions: List[str]) -> str:
        for name in _ACTION_PREFERENCE:
            if name in actions:
                return name
        return actions[0] if actions else "argue"

    def speak(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = dict(params or {})
        want = str(params.pop("capability", "") or params.pop("role", "")).strip()
        info = next((r for r in self.roles() if r["capability"] == want), None) if want \
            else self._my_role()
        if info is None:
            raise ValueError(f"没有这个角色：{want}")
        if not want:
            want = info["capability"]
        action = self._pick_action(info["actions"])
        topic = str(params.get("topic") or "").strip()
        if not topic:
            raise ValueError("缺 topic：同一张桌子按议题隔离")
        params["topic"] = topic
        task = self._submit(info["capability"], action, params, self.timeout_s)
        state = task.get("state")
        if state != "succeeded":
            err = (task.get("error") or {})
            raise RuntimeError(f"{info['capability']}/{action} 没跑成（{state}）："
                               f"{err.get('message') or err.get('code') or '未知原因'}")
        result = task.get("result") or {}
        text = str(result.get("text") or "").strip()
        if not text:
            raise RuntimeError(f"{info['capability']}/{action} 没返回正文（text）")
        seq = self._post(topic, want, text, result.get("stance"))
        return {"seq": seq, "topic": topic, "capability": want, "action": action,
                "stance": result.get("stance") or "", "text": text,
                "state": "succeeded"}

    def _post(self, topic: str, role: str, text: str, stance: Any) -> int:
        conn = self._conn()
        try:
            cur = conn.execute(
                "INSERT INTO speech(topic, role, text, stance, ts) VALUES(?,?,?,?,?)",
                (topic, role, text, str(stance or "").strip() or None, time.time()))
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    def read(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        topic = str(params.get("topic") or "").strip()
        if not topic:
            raise ValueError("缺 topic：没议题就不知道读哪一桌")
        since = max(0, int(params.get("since") or 0))
        limit = max(1, min(int(params.get("limit") or 50), 200))
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM speech WHERE topic=? AND id>? ORDER BY id LIMIT ?",
                (topic, since, limit)).fetchall()
            total = conn.execute("SELECT COUNT(*) AS n FROM speech WHERE topic=?",
                                 (topic,)).fetchone()["n"]
            items = [{"seq": int(r["id"]), "role": r["role"], "text": r["text"],
                      "stance": r["stance"] or "", "at": r["ts"]} for r in rows]
            return {"topic": topic, "items": items, "count": len(items),
                    "next_since": items[-1]["seq"] if items else since, "total": int(total)}
        finally:
            conn.close()

    def state(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        topic = str(params.get("topic") or "").strip()
        if not topic:
            raise ValueError("缺 topic")
        roles = [str(r) for r in (params.get("roles") or []) if str(r).strip()] or \
            [r["capability"] for r in self.roles()]
        conn = self._conn()
        try:
            total = conn.execute("SELECT COUNT(*) AS n FROM speech WHERE topic=?",
                                 (topic,)).fetchone()["n"]
            spoken = sorted({r["role"] for r in conn.execute(
                "SELECT role FROM speech WHERE topic=?", (topic,))})
            pending = [r for r in roles if r not in spoken]
            return {"topic": topic, "spoken": spoken, "pending": pending,
                    "next": pending[0] if pending else "", "total": int(total)}
        finally:
            conn.close()

    # ---------- 分发 ----------
    def call(self, action: str, args: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        fn = {"roster": self.roster, "claim": self.claim, "release": self.release,
              "speak": self.speak, "read": self.read, "state": self.state}.get(action)
        if fn is None:
            raise ValueError(f"未知协调者动作：{action}")
        return fn(args or {})