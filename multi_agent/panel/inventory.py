"""面板的「账本」：把 profile（组织关系）+ Hub（真实在跑什么）+ 认领/派活状态合成一份视图。

三份状态各有来源，不能混着算
--------------------------
- **组织关系**来自 profile：谁归谁、挂什么、用哪个模型。要改就改 YAML/overlay。
- **运行态**来自 Hub：`/v1/agents` 谁在线、`/v1/tasks` 谁在忙。Hub 没起就是未知，
  不假装空闲（未知 ≠ 空闲，否则面板会把同一角色派给两个人）。
- **认领/派活**来自本面板的 state 文件：谁把哪个角色领走了、派了哪些活。

认领为什么是原子的
------------------
一个角色就是一个工位。面板与 CLI、多个浏览器标签会同时点，落到「先读后写」的
写法上就会两个人抢到同一席位。所以占用检查与写盘在同一把 `threading.Lock` 里完成，
并顺手核对模型是否可派活（模型空 = 这活派出去也没人干得动）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin

from .profile import Profile, ProfileError, load_profile

TERMINAL = ("succeeded", "failed", "cancelled", "expired")


def _now() -> float:
    return time.time()


class HubProbe:
    """只读探针：拿在线 Agent 与在跑任务。连不上就把 `online=False` 交给上层显示。"""

    def __init__(self, url: str = "", token: str = "", timeout: float = 2.5):
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def _get(self, path: str) -> Dict[str, Any]:
        import urllib.request

        req = urllib.request.Request(self.url + path, method="GET")
        if self.token:
            req.add_header("X-Hub-Token", self.token)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))

    def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        import urllib.request

        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        if self.token:
            req.add_header("X-Hub-Token", self.token)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))

    def snapshot(self) -> Dict[str, Any]:
        if not self.configured:
            return {"configured": False, "online": False, "agents": [], "tasks": [],
                    "error": "未配置 hub.url（面板只看组织关系，不连运行态）"}
        try:
            agents = self._get("/v1/agents").get("agents", [])
            tasks = self._get("/v1/tasks?limit=200").get("tasks", [])
            return {"configured": True, "online": True, "agents": agents,
                    "tasks": tasks, "error": ""}
        except Exception as e:  # 网络类失败不抛给页面，交给上层显「离线」
            return {"configured": True, "online": False, "agents": [], "tasks": [],
                    "error": f"{type(e).__name__}: {e}"}

    def submit(self, capability: str, action: str, params: Dict[str, Any],
               agent_id: str = "") -> Dict[str, Any]:
        body: Dict[str, Any] = {"capability": capability, "action": action,
                                "params": params}
        if agent_id:
            body["agent_id"] = agent_id
        return self._post("/v1/tasks", body)


class PanelState:
    """profile + 认领/派活状态 + Hub 快照。线程安全，单进程内存态 + JSON 落盘。"""

    def __init__(self, profile_path: str, state_path: Optional[str] = None,
                 overlay: Optional[str] = None, hub: Optional[HubProbe] = None):
        self.profile_path = str(profile_path)
        self.overlay_path = overlay or ""
        self.profile: Profile = load_profile(profile_path, overlay=overlay)
        hub_cfg = self.profile.hub or {}
        token = ""
        if hub_cfg.get("token_env"):
            token = os.environ.get(str(hub_cfg["token_env"]), "")
        token = token or os.environ.get("MULTI_AGENT_TOKEN", "")
        self.hub = hub or HubProbe(url=str(hub_cfg.get("url") or ""), token=token)
        default_state = Path(self.profile_path).expanduser().with_suffix(".panel_state.json")
        self.state_path = Path(state_path or os.environ.get("MULTI_AGENT_PANEL_STATE")
                               or default_state)
        self._lock = threading.RLock()
        self._claims: Dict[str, Dict[str, Any]] = {}
        self._tasks: List[Dict[str, Any]] = []
        self._load_state()

    # ---------- 持久化 ----------
    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except ValueError:
            return
        self._claims = dict(raw.get("claims") or {})
        self._tasks = list(raw.get("tasks") or [])

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"claims": self._claims, "tasks": self._tasks}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    # ---------- 读 ----------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            hub = self.hub.snapshot()
            busy = self._busy_by_role(hub)
            prof = self.profile
            return {
                "profile": {"name": prof.name, "title": prof.title, "mode": prof.mode,
                            "kind": prof.kind, "description": prof.description,
                            "source": prof.source, "overlay": prof.overlay},
                "counts": prof.counts(),
                "hub": {"configured": hub["configured"], "online": hub["online"],
                        "error": hub["error"],
                        "agents_alive": sum(1 for a in hub["agents"] if a.get("alive")),
                        "tasks_running": sum(1 for t in hub["tasks"]
                                             if t.get("state") not in TERMINAL)},
                "agents": [self._agent_view(a, hub, busy) for a in prof.agents.values()],
                "roles": [self._role_view(r, hub, busy) for r in prof.roles.values()],
                "skills": [s.as_dict() for s in prof.skills.values()],
                "knowledge": [k.as_dict() for k in prof.knowledge.values()],
                "models": [m.as_dict() for m in prof.models.values()],
                "tasks": self._tasks[-200:],
                "templates": [t.as_dict() for t in prof.tasks],
                "warnings": list(prof.warnings),
            }

    def _busy_by_role(self, hub: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        busy: Dict[str, Dict[str, Any]] = {}
        for t in hub.get("tasks") or []:
            if t.get("state") in TERMINAL:
                continue
            cap = t.get("capability")
            if cap:
                busy.setdefault(cap, t)
        return busy

    def _agent_view(self, agent, hub: Dict[str, Any], busy: Dict[str, Any]) -> Dict[str, Any]:
        d = self.profile.agent_view(agent)
        live = next((a for a in hub.get("agents") or [] if a.get("agent_id") == agent.id), None)
        d["registered"] = bool(live)
        d["alive"] = bool(live and live.get("alive"))
        d["claims"] = {r: c for r, c in self._claims.items()
                       if c.get("agent") == agent.id}
        return d

    def _role_view(self, role, hub: Dict[str, Any], busy: Dict[str, Any]) -> Dict[str, Any]:
        d = self.profile.role_view(role)
        claim = self._claims.get(role.name)
        task = busy.get(role.name)
        d["claim"] = dict(claim) if claim else None
        d["state"] = ("busy" if task else ("claimed" if claim else "idle"))
        d["running_task"] = ({"id": task.get("id"), "action": task.get("action"),
                              "agent_id": task.get("agent_id"), "state": task.get("state")}
                             if task else None)
        return d

    # ---------- 写：认领 / 释放 / 派活 / 建角色 ----------
    def claim(self, role_name: str, agent_id: str = "", owner: str = "") -> Dict[str, Any]:
        with self._lock:
            role = self.profile.roles.get(role_name)
            if role is None:
                return {"ok": False, "code": "role_missing",
                        "error": f"没有这个角色：{role_name!r}"}
            agent_id = agent_id or role.agent
            if agent_id and agent_id not in self.profile.agents:
                return {"ok": False, "code": "agent_missing",
                        "error": f"没有这个 Agent：{agent_id!r}"}
            cur = self._claims.get(role_name)
            # 同一 Agent 重复认领同一角色 = 幂等（页面重复点、两个标签页同时点）
            if cur and cur.get("agent") == agent_id:
                return {"ok": True, "role": role_name, "agent": agent_id, "idempotent": True}
            if agent_id:
                agent = self.profile.agents[agent_id]
                roles = [r for r in self.profile.roles.values() if r.agent == agent_id]
                if role.name not in [r.name for r in roles]:
                    return {"ok": False, "code": "not_in_agent",
                            "error": f"角色 {role_name!r} 不属于 Agent {agent_id!r}"}
                # 配额只数「别的角色」，否则第二次认领永远撞到自己
                inflight = sum(1 for name, c in self._claims.items()
                               if c.get("agent") == agent_id and name != role_name)
                if inflight >= int(agent.claim.get("max_inflight") or 1):
                    return {"ok": False, "code": "inflight_limit",
                            "error": (f"Agent {agent_id!r} 已达同时占用上限 "
                                      f"{agent.claim.get('max_inflight')}，先释放一个角色")}
            deployable = self.profile.deployable(role)
            if not deployable["ok"]:
                return {"ok": False, "code": deployable["code"],
                        "error": f"不可派活：{deployable['reason']}"}
            self._claims[role_name] = {"agent": agent_id, "owner": owner or agent_id,
                                       "ts": _now()}
            self._save_state()
            return {"ok": True, "role": role_name, "agent": agent_id}

    def release(self, role_name: str) -> Dict[str, Any]:
        with self._lock:
            if role_name not in self._claims:
                return {"ok": True, "role": role_name, "released": False}
            self._claims.pop(role_name, None)
            self._save_state()
            return {"ok": True, "role": role_name, "released": True}

    def dispatch(self, role_name: str, action: str = "", params: Optional[Dict[str, Any]] = None,
                 agent_id: str = "") -> Dict[str, Any]:
        """派活：先判可派活（模型！），再落到 Hub；Hub 离线就进本地面板待认领队列。"""
        with self._lock:
            role = self.profile.roles.get(role_name)
            if role is None:
                return {"ok": False, "code": "role_missing", "error": f"没有这个角色：{role_name!r}"}
            action = action or (role.actions[0] if role.actions else "")
            if action not in role.actions:
                return {"ok": False, "code": "action_missing",
                        "error": f"角色 {role_name!r} 不支持动作 {action!r}（可选：{role.actions}）"}
            deployable = self.profile.deployable(role)
            if not deployable["ok"]:
                return {"ok": False, "code": deployable["code"],
                        "error": f"不可派活：{deployable['reason']}"}
            owner = agent_id or role.agent
            task = {
                "id": "panel-" + uuid.uuid4().hex[:10], "capability": role_name,
                "action": action, "params": dict(params or {}), "agent_id": owner,
                "state": "queued", "created": _now(), "source": "panel",
                "model": deployable["model"], "hub_task": None, "error": "",
            }
            if self.hub.configured:
                try:
                    res = self.hub.submit(role_name, action, dict(params or {}), owner)
                    task["hub_task"] = (res.get("task") or {}).get("id") or res.get("id")
                    task["state"] = (res.get("task") or {}).get("state") or "submitted"
                except Exception as e:
                    task["error"] = f"Hub 提交失败：{type(e).__name__}: {e}"
                    task["state"] = "queued"
            self._tasks.append(task)
            self._claims.setdefault(role_name, {"agent": owner, "owner": owner, "ts": _now()})
            self._save_state()
            return {"ok": True, "task": task}

    def create_role(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """在面板上临时建一个角色：写 overlay（不动原 YAML），再重载 profile。"""
        name = str(payload.get("name") or "").strip()
        agent_id = str(payload.get("agent") or "").strip()
        actions = payload.get("actions") or []
        if isinstance(actions, str):
            actions = [a.strip() for a in actions.split(",") if a.strip()]
        if not name or not agent_id:
            return {"ok": False, "code": "bad_request", "error": "需要 name 与 agent"}
        if name in self.profile.roles:
            return {"ok": False, "code": "role_exists", "error": f"角色已存在：{name!r}"}
        if agent_id not in self.profile.agents:
            return {"ok": False, "code": "agent_missing", "error": f"没有这个 Agent：{agent_id!r}"}
        if not actions:
            return {"ok": False, "code": "bad_request", "error": "actions 不能为空"}
        entry = {"name": name, "agent": agent_id, "actions": list(actions),
                 "title": str(payload.get("title") or name),
                 "description": str(payload.get("description") or "面板临时创建"),
                 "instances": 1}
        if payload.get("model"):
            entry["model"] = str(payload["model"])
        if payload.get("skills"):
            entry["skills"] = list(payload["skills"])
        if payload.get("knowledge"):
            entry["knowledge"] = list(payload["knowledge"])
        with self._lock:
            overlay = self._overlay_file()
            data = {}
            if overlay.exists():
                try:
                    data = json.loads(overlay.read_text(encoding="utf-8")) or {}
                except ValueError:
                    data = {}
            data.setdefault("roles", [])
            data["roles"] = [r for r in data["roles"] if r.get("name") != name] + [entry]
            overlay.parent.mkdir(parents=True, exist_ok=True)
            overlay.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                self.profile = load_profile(self.profile_path, overlay=str(overlay))
            except ProfileError as e:
                data["roles"] = [r for r in data["roles"] if r.get("name") != name]
                overlay.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
                return {"ok": False, "code": "profile_invalid", "error": str(e)}
            agent = self.profile.agents.get(agent_id)
            if agent and name not in agent.roles:
                agent.roles.append(name)
            return {"ok": True, "role": self.profile.role_view(self.profile.roles[name]),
                    "overlay": str(overlay)}

    def _overlay_file(self) -> Path:
        if self.overlay_path:
            return Path(self.overlay_path).expanduser()
        src = Path(self.profile_path).expanduser()
        return src.with_suffix(".overlay.json")

    def reload(self) -> Dict[str, Any]:
        with self._lock:
            self.profile = load_profile(self.profile_path, overlay=self.overlay_path or None)
            return {"ok": True, "counts": self.profile.counts()}
