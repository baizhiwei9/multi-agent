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
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin

from .costs import collect_cost
from .profile import Profile, ProfileError, load_profile

TERMINAL = ("succeeded", "failed", "cancelled", "expired")


def _now() -> float:
    return time.time()


def _iso(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def _result_summary(result: Any, limit: int = 180) -> str:
    """任务结果的一行摘要，给「角色做了什么」看；不把整份报告塞进页面。"""
    if isinstance(result, dict):
        for key in ("text", "summary", "decision", "markdown", "reason", "error"):
            value = result.get(key)
            if value:
                text = str(value).replace("\n", " ").strip()
                return text[:limit] + ("…" if len(text) > limit else "")
        if "items" in result and isinstance(result["items"], list):
            return f"{len(result['items'])} 项"
        return ""
    if isinstance(result, list):
        return f"{len(result)} 项"
    return str(result or "")[:limit]


class HubProbe:
    """只读探针：拿在线 Agent 与在跑任务。连不上就把 `online=False` 交给上层显示。"""

    def __init__(self, url: str = "", token: str = "", timeout: float = 2.5,
                 offline: bool = False):
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        #: 快照离线导出：不是「没人填 hub.url」，而是「这次故意没探」。
        #: 两者在页面上必须区分，否则会让人以为 Hub 根本没配。
        self.offline = offline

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
        if self.offline:
            return {"configured": bool(self.url), "online": False, "offline": True,
                    "agents": [], "tasks": [],
                    "error": "离线导出：本次未探 Hub，运行态未知"}
        if not self.configured:
            return {"configured": False, "online": False, "offline": False,
                    "agents": [], "tasks": [],
                    "error": "未配置 hub.url（面板只看组织关系，不连运行态）"}
        try:
            agents = self._get("/v1/agents").get("agents", [])
            tasks = self._get("/v1/tasks?limit=200").get("tasks", [])
            return {"configured": True, "online": True, "offline": False, "agents": agents,
                    "tasks": tasks, "error": ""}
        except Exception as e:  # 网络类失败不抛给页面，交给上层显「离线」
            return {"configured": True, "online": False, "offline": False, "agents": [], "tasks": [],
                    "error": f"{type(e).__name__}: {e}"}

    def submit(self, capability: str, action: str, params: Dict[str, Any],
               agent_id: str = "", labels: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """提交任务。

        Hub 的 `/v1/tasks` 只认 `labels` 做路由，不认顶层 `agent_id`
        （见 `server._submit`）。把「指定 Agent」放进 labels：AgentRuntime
        注册时已经把 `agent_id` 写进 labels，这样路由才会真的只投给这一台。
        """
        body: Dict[str, Any] = {"capability": capability, "action": action,
                                "params": params}
        merged = dict(labels or {})
        if agent_id:
            merged["agent_id"] = agent_id
        if merged:
            body["labels"] = merged
        return self._post("/v1/tasks", body)

    def agents(self) -> Optional[List[Dict[str, Any]]]:
        """在线 Agent 清单；没配/连不上返回 None，由调用方决定怎么提示。"""
        if not self.configured or self.offline:
            return None
        try:
            return list(self._get("/v1/agents").get("agents") or [])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None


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
            activities = self._activity_rows(hub.get("tasks") or [])
            latest_root = ""
            for t in sorted(hub.get("tasks") or [],
                            key=lambda x: float(x.get("created") or 0), reverse=True):
                params = t.get("params") if isinstance(t.get("params"), dict) else {}
                if params.get("_round") and not params.get("_parent"):
                    latest_root = str(t.get("id") or "")
                    break
            task_ids = {str(t.get("id")) for t in hub.get("tasks") or [] if t.get("id")}
            task_ids.update(str(t.get("hub_task")) for t in self._tasks
                            if t.get("hub_task"))
            cost = collect_cost(app_name=prof.name, roles=prof.roles.keys(),
                                task_ids=task_ids)
            agents = [self._agent_view(a, hub, busy) for a in prof.agents.values()]
            return {
                "profile": {"name": prof.name, "title": prof.title, "mode": prof.mode,
                            "kind": prof.kind, "description": prof.description,
                            "source": prof.source, "overlay": prof.overlay},
                "counts": prof.counts(),
                "hub": {"configured": hub["configured"], "online": hub["online"],
                        "offline": bool(hub.get("offline")),
                        "error": hub["error"],
                        "agents_alive": sum(1 for a in hub["agents"] if a.get("alive")),
                        "tasks_running": sum(1 for t in hub["tasks"]
                                             if t.get("state") not in TERMINAL)},
                "agents": agents,
                "roles": [self._role_view(r, hub, busy, activities)
                          for r in prof.roles.values()],
                "skills": [s.as_dict() for s in prof.skills.values()],
                "knowledge": [k.as_dict() for k in prof.knowledge.values()],
                "models": [m.as_dict() for m in prof.models.values()],
                "tasks": self._tasks[-200:],
                "templates": [t.as_dict() for t in prof.tasks],
                "warnings": list(prof.warnings),
                "activity": activities[:200],
                "latest_round_task": latest_root,
                "idle_agents": [{"id": a["id"], "title": a["title"],
                                 "manager": a.get("manager") or "",
                                 "roles": [r for r in a.get("roles") or []],
                                 "model_kinds": a.get("model_kinds") or [],
                                 "models": a.get("models") or []}
                                for a in agents if a.get("alive") and a.get("idle")],
                "cost": cost,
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

    def task_graph(self, task_id: str) -> Dict[str, Any]:
        """一条派活（轮次）的 DAG：节点是 Hub 任务，边是 `_parent`。

        面板派活带 `_round`；嵌套派活由 HubClient.submit 自动继承同一个 round
        和 `_parent`。这样不管执行器内部怎么拆，图上都能看到「谁调用了谁」。
        """
        target_id = str(task_id or "").strip()
        if not target_id:
            return {"ok": False, "code": "bad_request", "error": "缺少任务 id"}
        with self._lock:
            hub = self.hub.snapshot()
            tasks = list(hub.get("tasks") or [])
            by_id = {str(t.get("id")): t for t in tasks if t.get("id")}
            local = next((t for t in self._tasks
                          if str(t.get("id")) == target_id
                          or str(t.get("hub_task") or "") == target_id), None)
            if target_id not in by_id and local and local.get("hub_task"):
                target_id = str(local["hub_task"])
            target = by_id.get(target_id)
            if target is None:
                if local is None:
                    return {"ok": False, "code": "task_missing",
                            "error": f"没有这个任务：{task_id!r}"}
                return self._local_graph(local)

            def p(t: Dict[str, Any]) -> Dict[str, Any]:
                return t.get("params") if isinstance(t.get("params"), dict) else {}

            round_id = str(p(target).get("_round") or target_id)
            selected: Dict[str, Dict[str, Any]] = {
                tid: t for tid, t in by_id.items()
                if str(p(t).get("_round") or "") == round_id
            }
            selected[target_id] = target
            # 把祖先链补上（子任务可能只有 _parent 而没有 round）。
            queue = list(selected)
            while queue:
                cur = selected[queue.pop()]
                parent_id = str(p(cur).get("_parent") or "")
                if parent_id and parent_id in by_id and parent_id not in selected:
                    selected[parent_id] = by_id[parent_id]
                    queue.append(parent_id)
            # 再把同 round 内已选中节点的后代补上。
            changed = True
            while changed:
                changed = False
                for tid, t in by_id.items():
                    if tid in selected:
                        continue
                    if str(p(t).get("_parent") or "") in selected:
                        selected[tid] = t
                        changed = True

            nodes: List[Dict[str, Any]] = []
            edges: List[Dict[str, str]] = []
            for tid, t in selected.items():
                parent_id = str(p(t).get("_parent") or "")
                params = p(t)
                nodes.append({
                    "id": tid, "capability": t.get("capability") or "",
                    "action": t.get("action") or "",
                    "state": t.get("state") or "",
                    "agent_id": t.get("agent_id") or "",
                    "parent": parent_id,
                    "round": params.get("_round") or "",
                    "created_iso": _iso(t.get("created")),
                    "updated_iso": _iso(t.get("updated")),
                    "summary": _result_summary(t.get("result")),
                    "error": _result_summary(t.get("error")),
                    "root": tid == target_id,
                })
                if parent_id and parent_id in selected:
                    edges.append({"from": parent_id, "to": tid})
            nodes.sort(key=lambda n: (0 if n["root"] else 1, n["created_iso"], n["id"]))
            task_ids = {str(t.get("id")) for t in tasks if t.get("id")}
            cost = collect_cost(app_name=self.profile.name,
                                roles=self.profile.roles.keys(), task_ids=task_ids)
            round_cost = next((r for r in cost.get("rounds") or []
                               if str(r.get("round")) == round_id), None)
            return {"ok": True, "task_id": target_id, "round": round_id,
                    "nodes": nodes, "edges": edges, "cost": round_cost,
                    "currency": cost.get("currency") or "CNY",
                    "window_hours": cost.get("window_hours")}

    def _local_graph(self, task: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(task.get("id") or "")
        node = {
            "id": tid, "capability": task.get("capability") or "",
            "action": task.get("action") or "", "state": task.get("state") or "",
            "agent_id": task.get("agent_id") or "", "parent": "",
            "round": task.get("round") or "",
            "created_iso": _iso(task.get("created")), "updated_iso": "",
            "summary": "", "error": _result_summary(task.get("error")),
            "root": True,
        }
        return {"ok": True, "task_id": tid, "round": node["round"] or tid,
                "nodes": [node], "edges": [], "cost": None, "currency": "CNY",
                "window_hours": 0}

    def _agent_view(self, agent, hub: Dict[str, Any], busy: Dict[str, Any]) -> Dict[str, Any]:
        d = self.profile.agent_view(agent)
        live = next((a for a in hub.get("agents") or [] if a.get("agent_id") == agent.id), None)
        d["registered"] = bool(live)
        d["alive"] = bool(live and live.get("alive"))
        d["claims"] = {r: c for r, c in self._claims.items()
                       if c.get("agent") == agent.id}
        # 空闲不是只看进程在线：只在线的且手里没有「在跑/已认领」的角色，才叫可接活。
        states = {}
        kinds = set()
        models: Dict[str, Dict[str, Any]] = {}
        for name in agent.roles:
            role = self.profile.roles.get(name)
            if role is None:
                continue
            states[name] = ("busy" if name in busy
                            else ("claimed" if name in self._claims else "idle"))
            model = self.profile.effective_model(role)
            if model is not None:
                kinds.add(model.kind)
                models[model.key] = {"key": model.key, "kind": model.kind,
                                     "model": model.model}
        d["role_states"] = states
        d["model_kinds"] = sorted(kinds)
        d["models"] = list(models.values())
        d["idle"] = bool(d["alive"]) and bool(states) and all(
            s == "idle" for s in states.values())
        return d

    def _activity_rows(self, hub_tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Hub 历史任务 + 本面板本地任务，按角色活动合并（同一条 Hub 任务只出现一次）。"""
        hub_ids = {str(t.get("id")) for t in hub_tasks if t.get("id")}
        rows: List[Dict[str, Any]] = []
        for t in hub_tasks:
            params = t.get("params") if isinstance(t.get("params"), dict) else {}
            rows.append({
                "id": t.get("id"), "role": t.get("capability") or "",
                "action": t.get("action") or "", "agent_id": t.get("agent_id") or "",
                "state": t.get("state") or "", "created": t.get("created"),
                "created_iso": _iso(t.get("created")),
                "updated_iso": _iso(t.get("updated")),
                "round": params.get("_round") or "",
                "summary": _result_summary(t.get("result")),
                "error": _result_summary(t.get("error")),
                "source": "hub",
            })
        for t in self._tasks:
            hub_id = t.get("hub_task")
            if hub_id and str(hub_id) in hub_ids:
                continue
            rows.append({
                "id": t.get("id"), "role": t.get("capability") or "",
                "action": t.get("action") or "",
                "agent_id": t.get("agent_id") or "",
                "state": t.get("state") or "", "created": t.get("created"),
                "created_iso": _iso(t.get("created")),
                "updated_iso": "",
                "round": t.get("round") or "",
                "summary": "", "error": _result_summary(t.get("error")),
                "source": "panel",
            })
        rows.sort(key=lambda r: float(r.get("created") or 0), reverse=True)
        return rows

    def _role_view(self, role, hub: Dict[str, Any], busy: Dict[str, Any],
                   activities: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        d = self.profile.role_view(role)
        claim = self._claims.get(role.name)
        task = busy.get(role.name)
        activity = [a for a in (activities or []) if a.get("role") == role.name][:8]
        d["claim"] = dict(claim) if claim else None
        d["state"] = ("busy" if task else ("claimed" if claim else "idle"))
        d["running_task"] = ({"id": task.get("id"), "action": task.get("action"),
                              "agent_id": task.get("agent_id"), "state": task.get("state")}
                             if task else None)
        d["activity"] = activity
        d["last_activity"] = activity[0] if activity else None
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
                 agent_id: str = "", model_kind: str = "") -> Dict[str, Any]:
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
            model_kind = str(model_kind or "").strip().lower()
            if model_kind:
                if model_kind not in ("judge", "think"):
                    return {"ok": False, "code": "bad_request",
                            "error": "model_kind 只能是 judge / think"}
                actual = str((deployable.get("model") or {}).get("kind") or "")
                if actual != model_kind:
                    return {"ok": False, "code": "model_kind_mismatch",
                            "error": (f"任务要求 {model_kind} 模型，但角色 {role_name!r} "
                                      f"绑的是 {actual or '未配置'} 模型；"
                                      "不能把任务派到不对应的模型类型")}
            owner = agent_id or role.agent
            if owner and owner not in self.profile.agents:
                return {"ok": False, "code": "agent_missing",
                        "error": f"没有这个 Agent：{owner!r}"}
            if agent_id and role.agent and agent_id != role.agent:
                return {"ok": False, "code": "not_in_agent",
                        "error": f"角色 {role_name!r} 不属于 Agent {agent_id!r}"}
            # Hub 上真实的 Agent 进程 id 可能与 profile 里的团队 id 不同
            # （一个 worker 兼多组角色时就是这样）。先查在线席位：
            # - 目标团队真的在线且支持这个角色/动作：按 labels.agent_id 精确投递；
            # - 否则不拿团队 id 当硬标签，退回到按 capability/action 路由；
            # - 在线但没有任何席位支持：直接拒绝，不把任务丢出去等失败。
            live = self.hub.agents() if self.hub.configured else None
            target_label = owner
            if live is not None:
                supports = [a for a in live
                            if a.get("alive")
                            and any(str(r.get("name")) == role_name
                                    and action in (r.get("actions") or [])
                                    for r in (a.get("roles") or []))]
                if not supports:
                    return {"ok": False, "code": "agent_offline",
                            "error": (f"没有在线席位支持 {role_name}/{action}；"
                                      "先把对应的 Agent 进程接上 Hub")}
                live_ids = {str(a.get("agent_id") or "") for a in supports}
                if owner in live_ids:
                    target_label = owner
                else:
                    target_label = ""
            user_params = dict(params or {})
            # 一次派活 = 一轮（round）：模型调用账本按这个 id 归并，
            # 面板最后才能把「这一轮」各角色的花费加在一起。
            round_id = str(user_params.get("_round") or "round-" + uuid.uuid4().hex[:10])
            wire_params = dict(user_params)
            wire_params.setdefault("_round", round_id)
            wire_params.setdefault("_app", self.profile.name)
            task = {
                "id": "panel-" + uuid.uuid4().hex[:10], "capability": role_name,
                "action": action, "params": user_params, "agent_id": owner,
                "round": round_id,
                "state": "queued", "created": _now(), "source": "panel",
                "model": deployable["model"], "model_kind": model_kind,
                "requested_agent": agent_id, "routed_agent": target_label,
                "hub_task": None, "error": "",
            }
            if self.hub.configured:
                try:
                    res = self.hub.submit(role_name, action, wire_params, target_label)
                    task["hub_task"] = (res.get("task") or {}).get("id") or res.get("id")
                    task["state"] = (res.get("task") or {}).get("state") or "submitted"
                except Exception as e:
                    task["error"] = f"Hub 提交失败：{type(e).__name__}: {e}"
                    task["state"] = "queued"
            self._tasks.append(task)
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
