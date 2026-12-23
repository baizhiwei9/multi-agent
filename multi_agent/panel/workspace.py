"""园区视图（workspace）：园区面板托管多个入驻公司/部门（AK 应用等）。

为什么是「公司/部门 + 连接器」而不是给每个项目写子类
------------------------------------------------
- 项目代码（`examples/detective_panel`、`projects/trade/futures_balance.py` …）
  继续独立存在，不继承面板、不反向依赖 UI；
- 每个入驻公司/部门只需要一份 profile（角色 / 技能 / 知识库 / 模型）和
  一个连接器名，当前只有通用连接器 `hub`：读该部门 profile 的 Hub，
  按角色取任务历史与 usage 账本；
- 以后要接某个项目的专有数据（比如 debate 的整局结果），在连接器层加，
  不用动项目本身，也不用复制一份管理页面。

启动：
    multi-agent panel --workspace config/panel_workspace.yaml
"""
from __future__ import annotations

import functools
import html
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore

from .inventory import HubProbe, PanelState
from .profile import ProfileError, load_profile

RESOURCE_ROLE = "park/resource"


def _synchronized(method):
    """WorkspaceState 级可重入锁：保护 apps/state 与租约选择，避免并发半更新。"""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._lock = lock
        with lock:
            return method(self, *args, **kwargs)
    return wrapper


class WorkspaceError(ValueError):
    """workspace 配置本身不合法。"""


@dataclass
class AppSpec:
    id: str
    title: str = ""
    profile_path: str = ""
    connector: str = "hub"
    description: str = ""


@dataclass
class Workspace:
    name: str
    title: str = ""
    description: str = ""
    source: str = ""
    companies_dir: str = ""
    apps: List[AppSpec] = field(default_factory=list)
    server_develop: Dict[str, Any] = field(default_factory=dict)


def _resolve_path(raw: str, workspace_dir: Path) -> Path:
    """profile 路径：绝对路径 / 相对 workspace / 相对仓库根 / 按 profile 名补全。"""
    repo_root = Path(__file__).resolve().parents[2]
    text = str(raw).strip()
    candidate = Path(text).expanduser()
    tries: List[Path] = []
    if candidate.is_absolute():
        tries.append(candidate)
    else:
        tries += [Path.cwd() / candidate, workspace_dir / candidate,
                  workspace_dir.parent / candidate, repo_root / candidate]
        if not candidate.suffix:
            tries.append(repo_root / "config" / "profiles" / (text + ".yaml"))
    for path in tries:
        if path.exists():
            return path.resolve()
    raise WorkspaceError(f"profile 不存在：{raw!r}（workspace 在 {workspace_dir}）")


def load_workspace(path: str) -> Workspace:
    if yaml is None:  # pragma: no cover
        raise WorkspaceError("需要 PyYAML：pip install pyyaml")
    src = Path(path).expanduser().resolve()
    if not src.exists():
        raise WorkspaceError(f"workspace 不存在：{src}")
    raw = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise WorkspaceError("workspace 顶层应为映射")
    apps_raw = raw.get("apps") or []
    if not isinstance(apps_raw, list) or not apps_raw:
        raise WorkspaceError("workspace.apps 不能为空")
    ws = Workspace(
        name=str(raw.get("workspace") or src.stem),
        title=str(raw.get("title") or ""),
        description=str(raw.get("description") or ""),
        source=str(src),
        companies_dir=str((src.parent / str(
            raw.get("companies_dir") or raw.get("parks_dir") or "companies")).resolve()),
    )
    sd_raw = raw.get("server_develop")
    if sd_raw is False:
        ws.server_develop = {"enabled": False}
    elif sd_raw in (None, True):
        ws.server_develop = {}
    elif isinstance(sd_raw, dict):
        ws.server_develop = dict(sd_raw)
    else:
        raise WorkspaceError("server_develop 应为映射或布尔值")
    seen: set = set()
    for item in apps_raw:
        if not isinstance(item, dict):
            raise WorkspaceError("apps[] 每项应为映射")
        app_id = str(item.get("id") or "").strip()
        profile = str(item.get("profile") or "").strip()
        if not app_id or not profile:
            raise WorkspaceError("apps[] 每项需要 id 与 profile")
        if app_id in seen:
            raise WorkspaceError(f"应用 id 重复：{app_id!r}")
        connector = str(item.get("connector") or "hub").strip()
        if connector not in ("hub",):
            raise WorkspaceError(f"应用 {app_id} 的 connector 未知：{connector!r}（可选：hub）")
        seen.add(app_id)
        ws.apps.append(AppSpec(
            id=app_id,
            title=str(item.get("title") or app_id),
            profile_path=str(_resolve_path(profile, src.parent)),
            connector=connector,
            description=str(item.get("description") or ""),
        ))
    return ws


class WorkspaceState:
    """多个应用的面板状态；每个应用各自一个 PanelState（各自 hub / overlay / state）。"""

    def __init__(self, workspace_path: str, *, offline: bool = False):
        self.workspace = load_workspace(workspace_path)
        self.offline = bool(offline)
        self._server_develop_manager = None
        self._server_develop_lock = threading.RLock()
        self._lock = threading.RLock()
        self._resource_leases: Dict[str, Dict[str, Any]] = {}
        self._app_installed_hooks: List[Any] = []
        self.apps: Dict[str, PanelState] = {}
        for app in self.workspace.apps:
            hub = HubProbe("", offline=True) if offline else None
            self.apps[app.id] = PanelState(app.profile_path, hub=hub)
        self.companies_dir = Path(self.workspace.companies_dir)
        self._load_companies()
        self._app_meta = {a.id: a for a in self.workspace.apps}

    def set_app_installed_hook(self, hook: Any) -> None:
        """登记新公司/部门后回调（PanelServer 用于动态拉起队列 worker）。"""
        if hook not in self._app_installed_hooks:
            self._app_installed_hooks.append(hook)

    @_synchronized
    def app(self, app_id: str) -> Optional[PanelState]:
        return self.apps.get(app_id)

    def default_app_id(self) -> str:
        return self.workspace.apps[0].id

    @_synchronized
    def _load_companies(self) -> None:
        """读 companies_dir 里由「部门入驻」登记的 profile；同 id 时动态部门覆盖静态配置。"""
        if not self.companies_dir.is_dir():
            return
        for path in sorted(self.companies_dir.glob("*.yaml")):
            try:
                prof = load_profile(str(path))
            except ProfileError:
                continue
            self._install_app(prof, path)

    @_synchronized
    def _install_app(self, prof: Any, path: Path) -> None:
        spec = AppSpec(id=prof.name, title=prof.title or prof.name,
                       profile_path=str(path), connector="hub",
                       description=prof.description)
        self.workspace.apps[:] = [a for a in self.workspace.apps
                                  if a.id != prof.name]
        self.workspace.apps.append(spec)
        old = self.apps.get(prof.name)
        if old is not None:
            try:
                old.stop_queue_worker(timeout=5.0)
            except Exception:
                pass
        hub = HubProbe("", offline=True) if self.offline else None
        new_state = PanelState(str(path), hub=hub)
        self.apps[prof.name] = new_state
        if hasattr(self, "_app_meta"):
            self._app_meta[prof.name] = spec
        for hook in list(self._app_installed_hooks):
            try:
                hook(new_state)
            except Exception:
                pass

    @staticmethod
    def _company_id_ok(company_id: str) -> bool:
        return bool(company_id) and all(c.isalnum() or c in "_.-" for c in company_id)

    @staticmethod
    def company_capability(company_id: str, role_name: str) -> str:
        """公司/部门能力命名空间：不同公司的同名角色（risk/logger/auditor）不会串线。"""
        text = str(role_name or "")
        prefix = company_id + "/"
        return text if text.startswith(prefix) else prefix + text

    def _default_hub_url(self) -> str:
        for st in self.apps.values():
            url = str((st.profile.hub or {}).get("url") or "")
            if url:
                return url
        return os.environ.get("MULTI_AGENT_HUB_URL", "")

    @_synchronized
    def register_company(self, manifest: Dict[str, Any]) -> Dict[str, Any]:
        """「部门入驻」：把 AK/项目提供的部门清单写成无固定 Agent 的 profile。

        manifest 只需要部门角色/动作/模型类型与 Hub 地址；Agent 是园区公共资源，
        由系统按公司/部门角色绑定，按 capability 调度。
        """
        if yaml is None:  # pragma: no cover
            return {"ok": False, "code": "yaml_missing",
                    "error": "需要 PyYAML 才能登记公司/部门"}
        if not isinstance(manifest, dict):
            return {"ok": False, "code": "bad_request", "error": "manifest 应为映射"}
        company_id = str(manifest.get("id") or manifest.get("company_id") or "").strip()
        if not self._company_id_ok(company_id):
            return {"ok": False, "code": "bad_request",
                    "error": "公司/部门 id 只能包含字母数字、下划线、点和短横线"}
        replace = bool(manifest.get("replace"))
        if company_id in self.apps and not replace:
            return {"ok": False, "code": "company_exists",
                    "error": f"公司/部门已存在：{company_id}"}
        raw_roles = manifest.get("roles") or []
        if not isinstance(raw_roles, list) or not raw_roles:
            return {"ok": False, "code": "bad_request",
                    "error": "公司/部门至少需要一个角色"}
        default_models: Dict[str, Dict[str, Any]] = {
            "think": {"kind": "think", "model": "deepseek-ai/DeepSeek-V4.1-Flash",
                      "provider": "panel", "token_env": "LLM_TOKEN",
                      "reasoning": False, "note": "公司/部门思考模型（默认档）"},
            "judge": {"kind": "judge", "model": "THUDM/GLM-4-9B-0414",
                      "provider": "panel", "token_env": "LLM_TOKEN",
                      "reasoning": False, "note": "公司/部门判别模型（默认档）"},
        }
        models = manifest.get("models") or default_models
        if not isinstance(models, dict) or not models:
            return {"ok": False, "code": "bad_request",
                    "error": "models 应为非空映射"}
        models = {str(k): dict(v) if isinstance(v, dict) else {"model": str(v)}
                  for k, v in models.items()}
        default_model = str(manifest.get("default_model") or next(iter(models)))
        roles: List[Dict[str, Any]] = []
        used = set()
        for raw in raw_roles:
            if not isinstance(raw, dict):
                return {"ok": False, "code": "bad_request",
                        "error": "roles[] 每项应为映射"}
            raw_name = str(raw.get("name") or raw.get("capability") or "").strip()
            actions = raw.get("actions") or []
            if not raw_name:
                return {"ok": False, "code": "bad_request",
                        "error": f"角色名缺失：{raw_name!r}"}
            name = self.company_capability(company_id, raw_name)
            if name in used:
                return {"ok": False, "code": "bad_request",
                        "error": f"角色名重复：{name!r}"}
            if not isinstance(actions, list) or not actions:
                return {"ok": False, "code": "bad_request",
                        "error": f"角色 {name} 需要 actions"}
            used.add(name)
            model_key = str(raw.get("model") or raw.get("model_kind")
                            or default_model).strip()
            if model_key not in models:
                kind = "judge" if model_key == "judge" else "think"
                models[model_key] = dict(default_models.get(kind) or default_models["think"])
            roles.append({
                "name": name, "title": str(raw.get("title") or ""),
                "agent": "", "actions": [str(a) for a in actions],
                "model": model_key,
                "description": str(raw.get("description") or raw.get("note") or ""),
            })
        if default_model not in models:
            default_model = next(iter(models))
        tasks: List[Dict[str, Any]] = []
        for raw in manifest.get("tasks") or []:
            if not isinstance(raw, dict):
                continue
            cap = str(raw.get("capability") or raw.get("role") or "").strip()
            act = str(raw.get("action") or "").strip()
            if not cap or not act:
                continue
            cap = self.company_capability(company_id, cap)
            tasks.append({
                "id": str(raw.get("id") or f"{cap}.{act}"),
                "title": str(raw.get("title") or ""),
                "capability": cap, "action": act,
                "agent": "", "model_kind": str(raw.get("model_kind") or ""),
                "params": dict(raw.get("params") or {}),
            })
        hub = manifest.get("hub") if isinstance(manifest.get("hub"), dict) else {}
        hub_url = str(hub.get("url") or manifest.get("hub_url")
                      or self._default_hub_url())
        profile = {
            "profile": company_id,
            "title": str(manifest.get("title") or company_id),
            "mode": "panel",
            "kind": str(manifest.get("kind") or "company"),
            "description": str(manifest.get("description") or ""),
            "hub": {
                "url": hub_url,
                "token_env": str(hub.get("token_env")
                                 or manifest.get("hub_token_env")
                                 or "MULTI_AGENT_TOKEN"),
            },
            "models": models,
            "default_model": default_model,
            "roles": roles,
            "tasks": tasks,
        }
        self.companies_dir.mkdir(parents=True, exist_ok=True)
        path = self.companies_dir / f"{company_id}.yaml"
        try:
            path.write_text(yaml.safe_dump(profile, allow_unicode=True,
                                           sort_keys=False), encoding="utf-8")
            prof = load_profile(str(path))
        except (OSError, ProfileError) as e:
            try:
                path.unlink()
            except OSError:
                pass
            return {"ok": False, "code": "company_invalid",
                    "error": f"公司/部门清单不合法：{e}"}
        self._install_app(prof, path)
        spec = self._app_meta[prof.name]
        return {"ok": True, "company": {
            "id": prof.name, "title": spec.title,
            "description": spec.description,
            "roles": [r.name for r in prof.roles.values()],
            "hub_url": str((prof.hub or {}).get("url") or ""),
        }, "created": True}

    @_synchronized
    def remove_agent(self, agent_id: str) -> Dict[str, Any]:
        """从园区公共资源移除 Agent：每个公司/部门清本地绑定，Hub 只会真正撤销一次。"""
        agent_id = str(agent_id or "").strip()
        if not agent_id:
            return {"ok": False, "code": "bad_request", "error": "需要 agent_id"}
        results = []
        for app in list(self.workspace.apps):
            st = self.apps.get(app.id)
            if st is not None:
                results.append({"company": app.id, **st.remove_agent(agent_id)})
        if not any(r.get("ok") for r in results):
            err = next((r for r in results if r.get("error")), None)
            return {"ok": False, "code": "agent_remove_failed",
                    "error": (err or {}).get("error") or "移除失败",
                    "results": results}
        return {"ok": True, "agent_id": agent_id, "results": results}

    @_synchronized
    def _hub_for_resources(self) -> Optional[HubProbe]:
        for st in self.apps.values():
            if getattr(st.hub, "configured", False):
                return st.hub
        return None

    @_synchronized
    def _resources(self) -> List[Dict[str, Any]]:
        rows = []
        for agent in (self.snapshot().get("live_agents") or []):
            if RESOURCE_ROLE in (agent.get("roles") or []):
                rows.append(agent)
        return rows

    @_synchronized
    def _prune_resource_leases_locked(self) -> None:
        now = time.time()
        for aid, row in list(self._resource_leases.items()):
            if float(row.get("expires") or 0) <= now:
                self._resource_leases.pop(aid, None)

    @_synchronized
    def lease_resource(self, company_id: str, agent_id: str = "") -> Dict[str, Any]:
        """公司/部门申请一台空闲 Agent；系统默认绑定该公司的全部角色。"""
        company_id = str(company_id or "").strip()
        if company_id not in self.apps:
            return {"ok": False, "code": "company_missing",
                    "error": f"没有这个公司/部门：{company_id!r}"}
        self._prune_resource_leases_locked()
        resources = self._resources()
        if not resources:
            return {"ok": False, "code": "no_resource",
                    "error": "园区还没有公共 Agent 资源（先启动 resource 资源）"}
        target = None
        if agent_id:
            target = next((a for a in resources if a.get("id") == agent_id), None)
            if target is None:
                return {"ok": False, "code": "resource_missing",
                        "error": f"没有这个 Agent 资源：{agent_id!r}"}
            if not target.get("alive"):
                return {"ok": False, "code": "resource_unavailable",
                        "error": f"Agent {agent_id} 不在线，不能申请"}
            if agent_id in self._resource_leases:
                return {"ok": False, "code": "resource_busy",
                        "error": f"Agent {agent_id} 已被预留，正在等待接入"}
            if target.get("companies"):
                return {"ok": False, "code": "resource_busy",
                        "error": f"Agent {agent_id} 仍绑定 {target.get('companies')}，"
                                 "全部员工释放后才能借给下一个公司/部门"}
            if int(target.get("in_use") or 0) > 0:
                return {"ok": False, "code": "resource_busy",
                        "error": f"Agent {agent_id} 还有任务在占用，不能申请"}
            if "available_slots" in target and int(target.get("available_slots") or 0) <= 0:
                return {"ok": False, "code": "resource_busy",
                        "error": f"Agent {agent_id} 没有可用槽位，不能申请"}
        else:
            idle = [a for a in resources
                    if a.get("alive") and str(a.get("id") or "") not in self._resource_leases
                    and not a.get("companies")
                    and int(a.get("in_use") or 0) == 0
                    and int(a.get("available_slots") or 0) > 0]
            if not idle:
                return {"ok": False, "code": "no_idle_resource",
                        "error": "没有空闲 Agent 资源；等当前占用释放后再申请"}
            target = idle[0]
        target_id = str(target.get("id") or "")
        hub = self._hub_for_resources()
        if hub is None:
            return {"ok": False, "code": "hub_missing", "error": "没有接通 Hub"}
        # 先在本地预留，异步 Hub lease 尚未反映到 snapshot 前，并发申请不会选中同一台。
        reservation = {"company_id": company_id, "expires": time.time() + 30.0}
        self._resource_leases[target_id] = reservation
        try:
            task = hub.submit(RESOURCE_ROLE, "lease",
                              {"company_id": company_id}, agent_id=target_id)
        except Exception as e:  # noqa: BLE001
            if self._resource_leases.get(target_id) is reservation:
                self._resource_leases.pop(target_id, None)
            return {"ok": False, "code": "lease_failed",
                    "error": f"申请失败：{type(e).__name__}: {e}"}
        return {"ok": True, "agent_id": target_id, "company_id": company_id,
                "task": task, "note": "已申请空闲 Agent；系统会绑定该公司的全部角色"}

    @_synchronized
    def release_resource(self, agent_id: str, company_id: str = "") -> Dict[str, Any]:
        """资源占用全部释放后，把整台 Agent 还回园区空闲池。"""
        agent_id = str(agent_id or "").strip()
        if not agent_id:
            return {"ok": False, "code": "bad_request", "error": "需要 agent_id"}
        target = next((a for a in self._resources() if a.get("id") == agent_id), None)
        if target is None:
            return {"ok": False, "code": "resource_missing",
                    "error": f"没有这个 Agent 资源：{agent_id!r}"}
        companies = list(target.get("companies") or [])
        if not companies:
            return {"ok": True, "agent_id": agent_id, "already_idle": True}
        if company_id and company_id not in companies:
            return {"ok": False, "code": "resource_mismatch",
                    "error": f"Agent {agent_id} 当前服务 {companies}，不是 {company_id}"}
        if int(target.get("in_use") or 0) > 0:
            return {"ok": False, "code": "resource_busy",
                    "error": f"Agent {agent_id} 还有员工占用（in_use="
                             f"{target.get('in_use')}），全部释放后才能回池"}
        hub = self._hub_for_resources()
        if hub is None:
            return {"ok": False, "code": "hub_missing", "error": "没有接通 Hub"}
        try:
            task = hub.submit(RESOURCE_ROLE, "release",
                              {"company_id": company_id}, agent_id=agent_id)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "code": "release_failed",
                    "error": f"释放失败：{type(e).__name__}: {e}"}
        self._resource_leases.pop(agent_id, None)
        return {"ok": True, "agent_id": agent_id, "task": task,
                "note": "释放命令已发给 Agent；它会解除公司角色并回空闲池"}

    @_synchronized
    def _companies_summary(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for app in self.workspace.apps:
            st = self.apps.get(app.id)
            if st is None:
                continue
            prof = st.profile
            roles = []
            for role in prof.roles.values():
                dep = prof.deployable(role)
                model = dep.get("model") or {}
                roles.append({
                    "capability": role.name, "title": role.title,
                    "actions": list(role.actions),
                    "model": model.get("model") or "",
                    "model_kind": model.get("kind") or "",
                    "description": role.description,
                })
            rows.append({
                "company": app.id, "title": app.title or prof.title,
                "description": app.description or prof.description,
                "roles": roles,
                "tasks": [{"id": t.id, "title": t.title, "capability": t.capability,
                           "action": t.action, "model_kind": t.model_kind}
                          for t in prof.tasks],
            })
        return rows

    @_synchronized
    def orchestrate_global(self, goal: str, params: Optional[Dict[str, Any]] = None,
                           planner=None, company_planner=None, *, wait: bool = False,
                           poll_interval: float = 0.15, timeout_s: float = 120.0,
                           idempotency_key: str = "") -> Dict[str, Any]:
        """公共入口：强思考模型先选公司/部门，再由该公司/部门拆单/派活。"""
        from .orchestrate import _extract_json

        goal = str(goal or "").strip()
        if not goal:
            return {"ok": False, "code": "bad_request", "error": "需要 goal"}
        companies = self._companies_summary()
        if not companies:
            return {"ok": False, "code": "no_company",
                    "error": "还没有登记任何公司/部门"}
        route_fn = planner
        if route_fn is None:
            from ..integrations import llm

            def route_fn(prompt: str, system: str) -> Dict[str, Any]:
                return llm.chat({"profile": "planner", "system": system,
                                 "prompt": prompt,
                                 "caller": "panel.workspace.route"})
        system = (
            "你是园区任务路由器。根据用户目标和各入驻公司/部门的职责/角色，"
            "选择唯一最合适的公司/部门。"
            "只输出 JSON：{\"company\":\"<company_id>\",\"reason\":\"简短理由\"}。"
            "不要输出其他文字。"
        )
        prompt = (
            f"用户目标：{goal}\n\n"
            f"入驻公司/部门目录（JSON）：\n{json.dumps(companies, ensure_ascii=False)}\n\n"
            "请选择最合适的公司/部门。"
        )
        source, degraded, reason = "llm", False, ""
        chosen = ""
        try:
            res = route_fn(prompt, system)
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "degraded": True, "reason": f"{type(e).__name__}: {e}"}
        if not isinstance(res, dict):
            res = {"ok": True, "text": str(res)}
        text = str(res.get("text") or res.get("content") or "")
        if res.get("ok") and not res.get("degraded") and text.strip():
            parsed = _extract_json(text) or {}
            candidate = str(parsed.get("company") or parsed.get("park") or parsed.get("id") or "").strip()
            if candidate in self.apps:
                chosen = candidate
                reason = str(parsed.get("reason") or "")
            else:
                reason = "思考模型没有给出合法公司/部门 id"
        else:
            reason = str(res.get("reason") or "思考模型不可用")
        if not chosen:
            best, best_score = "", 0
            low = goal.lower()
            for p in companies:
                score = 0
                if p["company"].lower() in low:
                    score += 3
                if str(p.get("title") or "").lower() in low:
                    score += 3
                for r in p.get("roles") or []:
                    if str(r.get("capability") or "").lower() in low:
                        score += 1
                    for act in r.get("actions") or []:
                        if str(act).lower() in low:
                            score += 1
                if score > best_score:
                    best, best_score = p["company"], score
            if best:
                chosen, source, degraded = best, "fallback", True
                reason = (reason or "思考模型不可用") + "；按目标中的公司/部门/角色关键词降级匹配"
            else:
                return {"ok": False, "code": "route_unavailable",
                        "error": "强思考模型未选出公司/部门，且目标里没有可匹配的公司/部门/角色",
                        "reason": reason,
                        "route": {"source": "none", "degraded": True,
                                  "reason": reason}}
        st = self.apps[chosen]
        result = st.orchestrate(
            goal, params=params or {}, planner=company_planner, wait=wait,
            poll_interval=poll_interval, timeout_s=timeout_s,
            idempotency_key=idempotency_key)
        spec = self._app_meta.get(chosen)
        return {
            "ok": bool(result.get("ok")),
            "company": {"id": chosen,
                     "title": (spec.title if spec else chosen)},
            "route": {"source": source, "degraded": degraded, "reason": reason},
            "result": result,
        }

    @_synchronized
    def snapshot(self) -> Dict[str, Any]:
        apps: List[Dict[str, Any]] = []
        totals = {"agents": 0, "roles": 0, "deployable_roles": 0, "tasks": 0}
        live: Dict[str, Dict[str, Any]] = {}
        for app in self.workspace.apps:
            state = self.apps[app.id]
            snap = state.snapshot()
            for key in totals:
                totals[key] += int((snap.get("counts") or {}).get(key) or 0)
            apps.append({
                "id": app.id, "title": app.title, "description": app.description,
                "connector": app.connector,
                "profile": snap.get("profile"), "counts": snap.get("counts"),
                "hub": snap.get("hub"), "roles": snap.get("roles"),
                "activity": snap.get("activity"), "cost": snap.get("cost"),
                "warnings": snap.get("warnings"),
            })
            for agent in snap.get("live_agents") or []:
                aid = str(agent.get("id") or "")
                if not aid:
                    continue
                row = live.setdefault(aid, dict(agent))
                roles = list(row.get("roles") or [])
                for r in agent.get("roles") or []:
                    if r not in roles:
                        roles.append(r)
                row["roles"] = roles
        # Agent 是园区公共资源：用「能力名 → 公司/部门」反查它能服务哪些公司/部门。
        role_companies: Dict[str, List[str]] = {}
        for app in self.workspace.apps:
            state = self.apps.get(app.id)
            if state is None:
                continue
            for role in state.profile.roles.values():
                role_companies.setdefault(role.name, [])
                if app.id not in role_companies[role.name]:
                    role_companies[role.name].append(app.id)
        for row in live.values():
            companies: List[str] = []
            for role_name in row.get("roles") or []:
                for pid in role_companies.get(str(role_name), []):
                    if pid not in companies:
                        companies.append(pid)
            row["companies"] = sorted(companies)
        return {
            "workspace": {"name": self.workspace.name, "title": self.workspace.title,
                          "description": self.workspace.description,
                          "source": self.workspace.source, "offline": self.offline,
                          "companies_dir": str(self.companies_dir),
                          "server_develop": {
                              "enabled": self.server_develop_enabled,
                              "title": str(self.workspace.server_develop.get("title")
                                           or "Server Develop"),
                          }},
            "apps": apps,
            "counts": totals,
            "live_agents": list(live.values()),
        }

    @property
    def server_develop_enabled(self) -> bool:
        return bool(self.workspace.server_develop.get("enabled", True))

    def server_develop_manager(self):
        """惰性创建 Server Develop 管理器；管理操作与运行记录落盘在其 work_root。"""
        with self._server_develop_lock:
            if self._server_develop_manager is None:
                from .server_develop import ServerDevelopManager

                self._server_develop_manager = ServerDevelopManager(
                    workspace_source=self.workspace.source,
                    config=self.workspace.server_develop)
            return self._server_develop_manager


def _esc(value: Any) -> str:
    return html.escape(str(value or ""))


def _hub_badge(hub: Dict[str, Any]) -> str:
    if hub.get("offline"):
        return '<span class="badge">离线导出 · 运行态未知</span>'
    if not hub.get("configured"):
        return '<span class="badge">Hub 未配置</span>'
    if hub.get("online"):
        return (f'<span class="badge ok">Hub 在线 · {int(hub.get("agents_alive") or 0)} Agent · '
                f'{int(hub.get("tasks_running") or 0)} 在跑</span>')
    return f'<span class="badge bad">Hub 离线</span>'


def _role_cost(cost: Dict[str, Any]) -> Dict[str, float]:
    return {str(r.get("role")): float(r.get("total") or 0)
            for r in (cost.get("roles") or [])}


def _money(value: Any, code: str = "CNY") -> str:
    prefix = "¥" if (code or "CNY") == "CNY" else f"{code} "
    return f"{prefix}{float(value or 0):.4f}"


def render_company_html(ws: Dict[str, Any], *, links: bool = True,
                        token: Optional[str] = None,
                        title: str = "园区管理台 · Multi-Agent",
                        base_path: str = "") -> str:
    """把 workspace 快照渲染成一张页面（服务端首页；也可直接做离线快照）。"""
    ws_info = ws.get("workspace") or {}
    base = str(base_path or "").rstrip("/")
    apps = ws.get("apps") or []
    cards: List[str] = []
    for app in apps:
        pid = app.get("id")
        prof = app.get("profile") or {}
        counts = app.get("counts") or {}
        cost = app.get("cost") or {}
        queue = app.get("task_queue") or {}
        queue_counts = queue.get("counts") or {}
        lr = cost.get("latest_round") or {}
        role_cost = _role_cost(cost)
        roles = app.get("roles") or []
        role_rows = []
        for role in roles:
            act = role.get("last_activity") or {}
            role_rows.append(
                "<tr>"
                f"<td><b>{_esc(role.get('name'))}</b>"
                f"<div class='muted'>{_esc(role.get('title'))}</div></td>"
                f"<td>{_esc(role.get('state') or 'idle')}</td>"
                f"<td>{_esc(role.get('agent') or '-')}</td>"
                f"<td>{_esc(act.get('action') or '-')}</td>"
                f"<td class='muted'>{_esc(act.get('created_iso') or '-')}</td>"
                f"<td class='muted'>{_esc(act.get('summary') or act.get('error') or '')}</td>"
                f"<td>{_money(role_cost.get(str(role.get('name')), 0), cost.get('currency'))}</td>"
                "</tr>")
        link = (f'<a href="{base}/?app={_esc(pid)}&token={_esc(token)}">进入这个部门 →</a>'
                if links and token else
                (f'<a href="{base}/?app={_esc(pid)}">进入这个部门 →</a>' if links else ""))
        cards.append(
            "<section class='card'>"
            f"<h2>{_esc(app.get('title') or pid)} "
            f"<code class='muted'>{_esc(pid)}</code> "
            f"<span class='badge'>{_esc(app.get('connector') or 'hub')}</span> "
            f"{_hub_badge(app.get('hub') or {})} {link}</h2>"
            f"<div class='muted'>{_esc(app.get('description') or prof.get('description') or '')}</div>"
            "<div class='metrics'>"
            f"<div class='metric'><b>{counts.get('agents', 0)}</b><span>Agent 小组</span></div>"
            f"<div class='metric'><b>{counts.get('roles', 0)}</b><span>角色（员工）</span></div>"
            f"<div class='metric'><b>{counts.get('deployable_roles', 0)}/{counts.get('roles', 0)}</b>"
            "<span>可派活</span></div>"
            f"<div class='metric'><b>{_money(lr.get('total'), cost.get('currency'))}</b>"
            f"<span>最近一轮费用 · {_esc(lr.get('round') or '-')}</span></div>"
            f"<div class='metric'><b>{_money(cost.get('total'), cost.get('currency'))}</b>"
            f"<span>近 {int(cost.get('window_hours') or 0)} 小时</span></div>"
            + (f"<div class='metric'><b>{queue_counts.get('running', 0)}"
               f"/{queue_counts.get('unfinished', 0)}</b>"
               "<span>任务库执行中 / 未完成</span></div>"
               if queue.get("enabled") else "")
            +
            "</div>"
            + (f"<div class='sub warn'>注意：{'；'.join(_esc(w) for w in app.get('warnings') or [])}</div>"
               if app.get("warnings") else "")
            + "<div style='overflow:auto'><table><thead><tr><th>角色</th><th>状态</th>"
              "<th>Agent</th><th>最近动作</th><th>时间</th><th>最近产出</th><th>角色费用</th>"
              "</tr></thead><tbody>"
            + ("".join(role_rows) or "<tr><td colspan='7' class='muted'>这个公司/部门还没有角色</td></tr>")
            + "</tbody></table></div></section>"
        )
    body = "".join(cards) or "<div class='muted'>园区里还没有入驻公司/部门</div>"
    nav_html = ""
    sd_info = ws_info.get("server_develop") or {}
    sd_enabled = bool(sd_info.get("enabled", True))
    sd_title = str(sd_info.get("title") or "Server Develop")
    sd_link = ""
    sd_card = ""
    if links:
        company_links = " ".join(
            f'<a class="navlink" href="{base}/?app={_esc(a.get("id"))}'
            f'{("&token=" + _esc(token)) if token else ""}">'
            f'{_esc(a.get("title") or a.get("id"))}</a>'
            for a in apps)
        if sd_enabled:
            sd_link = (f'<a class="navlink" href="{base}/server-develop'
                       f'{"?token=" + _esc(token) if token else ""}">{_esc(sd_title)}</a>')
            sd_card = (
                "<section class='card' id='serverDevelop'>"
                f"<h2>{_esc(sd_title)} <span class='badge'>开发 → 代码评审 → 测试 → 发布</span></h2>"
                "<div class='muted'>在输入框写开发需求，DSH harness 在隔离副本中开发；"
                "随后调用 code-review 与 test-gate，发现问题打回同一个会话继续修，"
                "评审和测试都通过后生成发布包。</div>"
                f"<div style='margin-top:8px'><a href='{base}/server-develop"
                f'{"?token=" + _esc(token) if token else ""}>进入 Server Develop →</a></div>'
                "</section>")
        nav_html = (
            "<div class='companynav'>"
            "<b>切换公司/部门：</b> "
            f"{company_links} "
            f"{sd_link} "
            f"<a href='{base}/api/workspace{('?token=' + _esc(token)) if token else ''}' target='_blank'>公共资源 JSON</a>"
            f" · <a href='#registration'>登记入口</a>"
            "</div>")
    live = ws.get("live_agents") or []
    pool_rows = []
    for agent in live:
        aid = str(agent.get("id") or "")
        roles = agent.get("roles") or []
        companies = agent.get("companies") or []
        is_resource = RESOURCE_ROLE in roles
        role_badges = " ".join(
            f"<span class='badge'>{_esc(r)}</span>" for r in roles) or "-"
        st = (f"<span class='badge ok'>在线 · 可用 {_esc(agent.get('available_slots'))}/"
              f"{_esc(agent.get('slots'))}</span>" if agent.get("alive")
              else "<span class='badge bad'>离线</span>")
        remove = (f"<button onclick=\"removeAgent('{_esc(aid)}')\">移除</button>"
                  if links else "")
        resource_actions = ""
        if is_resource:
            if companies:
                resource_actions = (f"<button onclick=\"releaseResource('{_esc(aid)}')\">"
                                    "释放</button> ")
            else:
                st = "<span class='badge ok'>空闲资源</span>"
                resource_actions = "<span class='badge ok'>空闲</span> "
        pool_rows.append(
            "<tr>"
            f"<td><b>{_esc(agent.get('title') or aid)}</b>"
            f"<div class='muted mono'>{_esc(aid)}</div></td>"
            f"<td>{role_badges}</td>"
            f"<td>{_esc(agent.get('model') or '-')}"
            f"{(' · ' + _esc(agent.get('model_kind'))) if agent.get('model_kind') else ''}</td>"
            f"<td>{_esc(agent.get('in_use'))}/{_esc(agent.get('slots'))}</td>"
            f"<td>{st}<div class='muted'>公司/部门：{_esc('、'.join(companies) or '-')}</div></td>"
            f"<td>{resource_actions}{remove}</td>"
            "</tr>")
    pool_html = (
        "<section class='card' id='pool'>"
        "<h2>园区公共 Agent 资源 <span class='badge'>机器资源</span></h2>"
        "<div class='muted'>Agent 是园区提供的公共资源；同一时刻只服务一个公司/部门，"
        "角色（员工）全部释放后才回空闲池；角色与知识库不跨公司混用。"
        "移除会从 Hub 拉黑并停止远端 attach。</div>"
        "<div style='overflow:auto'><table><thead><tr><th>Agent</th><th>角色</th>"
        "<th>模型</th><th>占用/槽位</th><th>状态 / 服务公司/部门</th><th></th></tr></thead><tbody>"
        + ("".join(pool_rows) or "<tr><td colspan='6' class='muted'>公共池里还没有在线 Agent</td></tr>")
        + "</tbody></table></div></section>")
    entry_html = ""
    if links:
        entry_html = (
            "<section class='card' id='globalEntry'>"
            "<h2>公共任务入口 <span class='badge ok'>强思考模型路由</span></h2>"
            "<div class='muted'>不切换公司/部门，直接输入目标；planner 强思考模型会先选公司/部门，"
            "再由该公司/部门按自身角色拆单派活。</div>"
            "<textarea id='globalGoal' rows='3' placeholder='例如：帮我看一下这周的流形因子研究'></textarea>"
            "<div style='margin-top:8px'><button id='globalBtn' onclick='globalOrchestrate()'>派给公司/部门</button> "
            "<span id='globalState' class='muted'></span></div>"
            "<pre id='globalResult' class='result mono' style='display:none'></pre>"
            "</section>")
    hub_url = ""
    for app in apps:
        candidate = str((app.get("hub") or {}).get("url") or "")
        if candidate:
            hub_url = candidate
            break
    company_options = "".join(
        f"<option value='{_esc(a.get('id'))}'>{_esc(a.get('title') or a.get('id'))}</option>"
        for a in apps)
    dept_example = json.dumps({
        "id": "new_dept",
        "title": "新部门",
        "roles": [
            {"name": "planner", "title": "规划", "actions": ["plan"], "model": "think"},
            {"name": "logger", "title": "日志", "actions": ["record"], "model": "judge"},
        ],
    }, ensure_ascii=False)
    hub_warning = ""
    if not hub_url:
        hub_warning = "当前还没有接通 Hub；远程 Agent 无法登记。"
    elif "127.0.0.1" in hub_url or "localhost" in hub_url:
        hub_warning = ("当前 Hub 地址是本机回环地址，远程机器访问不到；远程登记前需要把 Hub "
                       "暴露成它可达的地址（公网隧道或内网可达端口），再填到下面。")
    registration_html = ""
    if links:
        registration_html = f"""
<h2 id="registration">登记入口 <span class="count">两种：部门整队登记 / 远程 Agent 登记</span></h2>
<div class="reg-grid">
  <section class="card" id="deptRegister">
    <h2>部门登记 <span class="badge">整队入驻 · 本机 Agent 资源</span></h2>
    <div class="muted">把一个部门的<strong>整个团队</strong>登记进园区：<code>roles</code> 里写全部角色（员工）。
    登记后系统自动从本机空闲 Agent 资源池申请 1 台并绑定全部角色；不需要远程机器。</div>
    <textarea id="deptManifest" rows="8" placeholder="{_esc(dept_example)}"></textarea>
    <div style="margin:6px 0">
      <label><input type="checkbox" id="deptAutoLease" checked> 登记成功后自动申请一台本机空闲 Agent 资源</label>
    </div>
    <button class="primary" onclick="registerDepartment()">登记整个部门</button>
    <span class="muted" id="deptRegisterState"></span>
    <div class="sub muted">字段：<code>id</code>、<code>title</code>、<code>roles</code>；每个角色至少
    <code>name</code>/<code>actions</code>，可带 <code>title</code>、<code>model</code>。也可在 AK 侧用
    <code>shared.companies move-in</code> 提交同一份部门清单。</div>
  </section>
  <section class="card" id="agentRegister">
    <h2>远程 Agent 登记 <span class="badge">它在远程机器主动出站注册</span></h2>
    <div class="muted"><strong>当前本机 Agent</strong>（<code>agent-*</code>、<code>resource-*</code>）是
    <strong>AK Python 角色 Agent + DeepSeek</strong>（经 DSH 模型桥），不是 DSH 子 Agent，也不是 Claude/Codex。
    远程 Agent <strong>不是从面板拉进来</strong>；要在它所在机器执行登记命令，让它主动连接 Hub。
    远程集群就是每个实例用一个唯一的 Agent 名字/ID 重复登记。</div>
    <div class="reg-form">
      <label>Agent 名字（唯一 ID）<input id="remoteAgentId" value="remote-1"></label>
      <label>资源类型 / 运行时<select id="remoteAgentType" onchange="remoteTypeChanged()">
        <option value="ak">AK Python（DeepSeek / DSH 桥）</option>
        <option value="dsh">DSH（DeepSeek Harness）</option>
        <option value="claude">Claude Code</option>
        <option value="codex">Codex</option>
        <option value="openclaw">OpenClaw（龙虾）</option>
        <option value="hermes">Hermes</option>
      </select></label>
      <label id="remoteModeWrap">登记方式（AK Python）<select id="remoteAgentMode" onchange="remoteModeChanged()">
        <option value="resource">空闲资源（推荐）</option>
        <option value="serve">直接服务一个部门</option>
      </select></label>
      <label id="remoteCompanyWrap" hidden>直接服务部门<select id="remoteCompany">{company_options}</select></label>
      <label>槽位<input id="remoteAgentSlots" type="number" min="1" value="1"></label>
      <label>远程可达 Hub 地址<input id="remoteHubUrl" value="{_esc(hub_url)}" placeholder="http://..."></label>
      <label id="remoteRolesWrap" hidden style="flex:1;min-width:220px">角色（每行一个 NAME:act1,act2[:描述]）
        <textarea id="remoteAgentRoles" rows="2" placeholder="research_lab/research_intake:clarify"></textarea></label>
    </div>
    <button class="primary" onclick="genRemoteAgentCmd()">生成远程登记命令</button>
    <button onclick="copyRemoteAgentCmd()">复制命令</button>
    <span class="muted" id="remoteAgentState"></span>
    <pre id="remoteAgentCmd" class="result mono">先填 Agent 名字和 Hub 地址，再点“生成远程登记命令”。</pre>
    <div class="sub muted">AK Python 模式需要在远程机器有 AK 仓库（在仓库根目录执行）；
    DSH / Claude / Codex 等外部运行时需要装 multi-agent 和对应 CLI，且能访问上面的 Hub 地址。
    命令里的 Hub token 用环境变量 <code>MULTI_AGENT_TOKEN</code> 传入，不要写明文。
    <strong>AK Python</strong> 的 <code>resource</code> 模式登记后进入空闲资源池，部门页点
    「申请空闲 Agent 资源」即可租用；<strong>DSH / Claude / Codex 等外部运行时</strong>用
    <code>multi-agent attach</code> 按固定角色接入，需要远程机装对应 CLI（Claude Code、Codex、DSH 等），
    当前不会进入 AK Python 的租约池。</div>
    <div class="sub warn">{_esc(hub_warning)}</div>
  </section>
</div>
"""
    offline_banner = ""
    if ws_info.get("offline"):
        offline_banner = ("<div class='banner'>静态快照（只读）· 生成时未连 Hub，"
                          "运行态显示为未知 · 按钮不会真的派活</div>")
    script_html = ""
    if links:
        script_html = """<script>
const TOKEN = __TOKEN__;
const BASE = __PANEL_BASE__;
async function api(path, body) {
  const headers = {"Content-Type": "application/json"};
  if (TOKEN) headers["X-Panel-Token"] = TOKEN;
  const r = await fetch((BASE || "") + path, {method: "POST", headers, body: JSON.stringify(body || {})});
  const t = await r.text();
  try { return JSON.parse(t); } catch (e) { return {ok: false, error: t}; }
}
const $ = id => document.getElementById(id);
function shellQuote(value) {
  return "'" + String(value).replace(/'/g, "'\\''") + "'";
}
async function registerDepartment() {
  const state = $("deptRegisterState");
  const raw = ($("deptManifest").value || "").trim();
  if (!raw) { state.textContent = "先粘贴部门清单 JSON"; return; }
  let manifest;
  try { manifest = JSON.parse(raw); }
  catch (e) { state.textContent = "部门清单不是合法 JSON：" + e.message; return; }
  const companyId = String(manifest.id || manifest.company_id || "").trim();
  if (!companyId) { state.textContent = "部门清单里需要 id（或 company_id）"; return; }
  state.textContent = "登记中…";
  try {
    const r = await api("/api/workspace/companies/register", manifest);
    if (!r.ok) throw new Error(r.error || "登记失败");
    const id = (r.company && r.company.id) || companyId;
    let note = "已登记：" + id;
    if ($("deptAutoLease").checked) {
      try {
        const lease = await api("/api/workspace/resources/lease", {company_id: id});
        note += lease.ok
          ? "；已申请本机 Agent 资源：" + (lease.agent_id || "")
          : "；部门已登记，但本机资源申请失败：" + (lease.error || "没有空闲资源");
      } catch (e) {
        note += "；部门已登记，但本机资源申请失败：" + e.message;
      }
    }
    state.textContent = note;
    alert(note);
    location.reload();
  } catch (e) {
    state.textContent = "登记失败：" + e.message;
    alert("部门登记失败：" + e.message);
  }
}
function remoteModeChanged() {
  const serve = $("remoteAgentType").value === "ak" && $("remoteAgentMode").value === "serve";
  $("remoteCompanyWrap").hidden = !serve;
}
function remoteTypeChanged() {
  const ak = $("remoteAgentType").value === "ak";
  $("remoteModeWrap").hidden = !ak;
  $("remoteRolesWrap").hidden = ak;
  remoteModeChanged();
}
function genRemoteAgentCmd() {
  const state = $("remoteAgentState");
  const id = ($("remoteAgentId").value || "").trim();
  const hub = ($("remoteHubUrl").value || "").trim();
  const type = $("remoteAgentType").value;
  const mode = $("remoteAgentMode").value;
  const slots = Math.max(1, parseInt($("remoteAgentSlots").value || "1", 10) || 1);
  if (!id) { state.textContent = "先填 Agent ID"; return; }
  if (!hub) { state.textContent = "先填远程可达的 Hub 地址"; return; }
  let cmd = "";
  if (type === "ak") {
    if (mode === "serve" && !$("remoteCompany").value) {
      state.textContent = "直接服务部门时需要选择部门"; return;
    }
    cmd = "python -m shared.companies "
      + (mode === "serve" ? "serve" : "resource")
      + " --hub-url " + shellQuote(hub)
      + " --hub-token \\"$MULTI_AGENT_TOKEN\\""
      + " --agent-id " + shellQuote(id)
      + " --slots " + slots
      + " --concurrency " + slots;
    if (mode === "serve") cmd += " --company " + shellQuote($("remoteCompany").value);
  } else {
    const roles = ($("remoteAgentRoles").value || "").split(/\\r?\\n/)
      .map(s => s.trim()).filter(Boolean);
    if (!roles.length) {
      state.textContent = "外部运行时需要至少填一行角色（如 research_lab/research_intake:clarify）";
      return;
    }
    cmd = "multi-agent attach --hub " + shellQuote(hub)
      + " --id " + shellQuote(id)
      + " --preset " + shellQuote(type)
      + " --token \\"$MULTI_AGENT_TOKEN\\""
      + " --slots " + slots
      + " --concurrency " + slots
      + " --label " + shellQuote("display_name=" + id)
      + " --label " + shellQuote("runtime=" + type);
    for (const role of roles) cmd += " --role " + shellQuote(role);
  }
  $("remoteAgentCmd").textContent = cmd;
  state.textContent = "命令已生成；在远程机器执行后回到这里刷新资源池。";
}
async function copyRemoteAgentCmd() {
  const state = $("remoteAgentState");
  const text = $("remoteAgentCmd").textContent || "";
  if (!text || text.indexOf("先填") === 0) { state.textContent = "先生成命令"; return; }
  try {
    await navigator.clipboard.writeText(text);
    state.textContent = "命令已复制";
  } catch (e) {
    prompt("复制下面的远程 Agent 登记命令：", text);
  }
}
async function globalOrchestrate() {
  const goalEl = document.getElementById("globalGoal");
  const stateEl = document.getElementById("globalState");
  const out = document.getElementById("globalResult");
  const btn = document.getElementById("globalBtn");
  const goal = (goalEl.value || "").trim();
  if (!goal) { stateEl.textContent = "请先写目标"; return; }
  btn.disabled = true; stateEl.textContent = "思考模型选公司/部门、拆单中…";
  out.style.display = "block"; out.textContent = "";
  try {
    const d = await api("/api/workspace/orchestrate", {goal: goal, wait: false});
    if (!d.ok) {
      stateEl.textContent = "没有派出去";
      out.textContent = JSON.stringify(d, null, 2);
      return;
    }
    const company = d.company || {}, route = d.route || {};
    const run = (d.result && d.result.run) || {};
    stateEl.textContent = "已进入公司/部门：" + (company.title || company.id);
    out.textContent = "公司/部门：" + (company.title || company.id)
      + "\\n路由：" + (route.source || "-") + (route.degraded ? "（降级）" : "")
      + (route.reason ? "\\n理由：" + route.reason : "")
      + "\\n编排：" + (run.id || "-") + " / " + (run.state || "-")
      + (run.plan_reason ? "\\n规划说明：" + run.plan_reason : "");
    const link = document.createElement("a");
    link.href = (BASE || "") + "/?app=" + encodeURIComponent(company.id || "")
      + (TOKEN ? "&token=" + encodeURIComponent(TOKEN) : "");
    link.textContent = "\\n进入这个部门查看编排 →";
    link.style.whiteSpace = "pre-wrap";
    out.appendChild(link);
  } catch (e) {
    stateEl.textContent = "请求失败";
    out.textContent = String(e);
  } finally {
    btn.disabled = false;
  }
}
async function removeAgent(id) {
  if (!confirm("从园区公共 Agent 资源移除 " + id + "？\\nHub 会摘除并拉黑它，远端 attach 会退出。")) return;
  const d = await api("/api/workspace/agents/remove", {agent_id: id});
  if (d.ok) { location.reload(); return; }
  alert("移除失败：" + (d.error || JSON.stringify(d)));
}
async function releaseResource(id) {
  if (!confirm("释放 " + id + " 当前绑定的公司/部门角色？\\n只有角色（员工）全部释放后才会回空闲池。")) return;
  const d = await api("/api/workspace/resources/release", {agent_id: id});
  if (d.ok) { location.reload(); return; }
  alert("释放失败：" + (d.error || JSON.stringify(d)));
}
</script>""".replace("__TOKEN__", json.dumps(token or "")).replace(
            "__PANEL_BASE__", json.dumps(base))
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(ws_info.get('title') or title)}</title>
<style>
:root {{ color-scheme: light dark; --bg:#f6f7f9; --fg:#1b1c1f; --card:#fff; --line:#8883;
         --muted:#6a6b70; --green:#1a7f37; --red:#b42318; --amber:#9a6700; --blue:#0b6bcb; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#141416; --fg:#e9e9ec; --card:#1d1d21; --muted:#9a9aa2; --line:#5554; }}
}}
body {{ font:14px/1.55 -apple-system,"Segoe UI","Noto Sans SC",sans-serif; margin:0;
        padding:18px 22px 70px; background:var(--bg); color:var(--fg); }}
h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:0 0 6px; }}
.top {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:12px; }}
.badge {{ font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--line);
          color:var(--muted); white-space:nowrap; }}
.badge.ok {{ color:var(--green); border-color:var(--green); }}
.badge.bad {{ color:var(--red); border-color:var(--red); }}
.muted {{ color:var(--muted); }} .warn {{ color:var(--amber); }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
         padding:12px 14px; margin:12px 0; }}
.metrics {{ display:flex; gap:8px; flex-wrap:wrap; margin:10px 0; }}
.metric {{ border:1px solid var(--line); border-radius:8px; padding:6px 11px; min-width:94px; }}
.metric b {{ display:block; font-size:17px; }} .metric span {{ font-size:11.5px; color:var(--muted); }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th, td {{ text-align:left; padding:5px 8px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ color:var(--muted); font-size:12px; }} code, .mono {{ font-family:ui-monospace,Menlo,monospace; font-size:12px; }}
a {{ color:var(--blue); text-decoration:none; }}
button, select {{ font:inherit; }}
button {{ border:1px solid var(--line); border-radius:7px; padding:4px 10px;
          background:var(--card); color:var(--fg); cursor:pointer; }}
button:hover {{ border-color:var(--blue); }}
textarea {{ width:100%; box-sizing:border-box; font:inherit; padding:8px;
            border:1px solid var(--line); border-radius:8px; background:var(--card);
            color:var(--fg); }}
.reg-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:12px; }}
.reg-grid .card {{ margin:0; }}
.reg-form {{ display:flex; gap:8px; flex-wrap:wrap; align-items:flex-end; margin:8px 0; }}
.reg-form label {{ display:flex; flex-direction:column; gap:3px; font-size:12px; color:var(--muted); }}
.reg-form input, .reg-form select {{ font:inherit; padding:4px 6px; border:1px solid var(--line);
                                    border-radius:6px; background:var(--card); color:var(--fg); }}
pre.result {{ margin:10px 0 0; padding:10px; border:1px solid var(--line);
              border-radius:8px; overflow:auto; white-space:pre-wrap; font-size:12px; }}
.companynav {{ margin:8px 0 14px; }}
.companynav a.navlink {{ display:inline-block; margin:2px 4px 2px 0; padding:2px 9px;
                         border:1px solid var(--line); border-radius:999px; }}
.banner {{ position:sticky; top:0; z-index:9; background:#fff3cd; color:#5c4400;
           border-bottom:1px solid #e0c98a; padding:6px 22px; font-size:12.5px;
           margin:-18px -22px 12px; }}
</style></head>
<body>
{offline_banner}
<div class="top">
  <h1>{_esc(ws_info.get('title') or ws_info.get('name') or title)}</h1>
  <span class="badge">园区 {_esc(ws_info.get('name'))}</span>
  <span class="badge">入驻公司/部门 {len(apps)}</span>
  <span style="flex:1"></span>
  <button onclick="location.reload()">刷新</button>
</div>
<div class="muted">{_esc(ws_info.get('description') or '')}</div>
{nav_html}
{sd_card}
{registration_html}
{entry_html}
{body}
{pool_html}
{script_html}
</body></html>
"""


def render_workspace_snapshot(workspace_path: str, out_path: str, *,
                              offline: bool = False,
                              when: Optional[str] = None) -> Dict[str, Any]:
    """把园区视图导成单文件 HTML（数据已在生成时读取，打开不再连 Hub）。"""
    state = WorkspaceState(workspace_path, offline=offline)
    snap = state.snapshot()
    snap.setdefault("workspace", {})["generated_at"] = when or datetime.now().strftime(
        "%Y-%m-%d %H:%M")
    html_text = render_company_html(snap, links=False)
    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_text, encoding="utf-8")
    return {"path": str(out), "bytes": out.stat().st_size,
            "counts": snap["counts"], "offline": offline, "when": when or "",
            "apps": [a["id"] for a in snap["apps"]]}
