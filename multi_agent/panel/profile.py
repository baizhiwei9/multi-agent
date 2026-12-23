"""面板配置（profile）：一份 YAML 描述「谁在干活、挂什么、用什么模型」。

为什么要单独一份 profile，而不是直接读 llm.json + projects
--------------------------------------------------------
`config/llm.json` 只答「端点与档位」，`projects/*.py` 只答「角色与流水线」，
两者都不答面板要答的那几个问题：**这个角色归哪个 Agent、拿哪几个技能、挂哪几个
知识库、用判别模型还是思考模型、现在能不能派活**。这些是「组织关系」而不是
「运行参数」，写进一份 YAML 才能被人直接改、被 diff、被当模板发出去。

三层校验（缺一层就会在派活后才炸）
----------------------------------
1. **引用存在**：`role.agent` / `role.model` / `role.skills[]` / `knowledge[]`
   必须指到已登记的东西，打错一个字符立刻报错，不静默忽略。
2. **归属唯一**：一个角色只能属于一个 Agent；同一 Agent 下角色名不能重复
   （角色名就是 Hub 上的 capability，重名等于两个员工共用一个工号）。
3. **可派活性**（本文件的核心）：有效模型按 `role.model → agent.model →
   default_model` 逐级回落，**一路为空就判 not deployable**，并把原因写清楚。
   面板据此把该角色的「派活」按钮置灰——不是等派到席位、跑到 handler 里
   才发现没 Key。

知识库的挂载口径（用户口径：Agent / 角色 / 技能都能挂）
--------------------------------------------------------
有效知识库 = 角色级 ∪ Agent 级 ∪ 技能级（去重保序，**角色级在前**）。
- 角色级：这一席位专读的材料，优先；
- Agent 级：小组内所有角色继承的公共材料；
- 技能级：技能自带的参考资料（技能换掉就一起走）。

overlay（面板改动不回写 YAML）
------------------------------
面板上新建角色、改模型这类操作写 `<profile>.overlay.json`，加载时合并。
原因：YAML 是要发出去的模板，被面板悄悄改掉就没人敢用；overlay 可删、可 diff、
可以「按模板重来一次」。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

try:  # 仓库已有 PyYAML 依赖（config/libraries/*.yaml 在用）
    import yaml
except ImportError:  # pragma: no cover - 环境缺依赖时给可读提示
    yaml = None  # type: ignore


class ProfileError(ValueError):
    """profile 本身不合法（引用错、重名、结构缺失）。"""


MODEL_KINDS = ("judge", "think")          # 判别模型 / 思考模型
CLAIM_DEFAULTS = {"enabled": False, "capabilities": [], "max_inflight": 1}
TASK_QUEUE_DEFAULTS = {
    "backend": "sqlite",
    "path": "",
    "host": "127.0.0.1",
    "port": 3306,
    "user": "",
    "password": "",
    "password_env": "",
    "database": "",
    "table": "ma_task_queue",
    "concurrency": 10,
    "poll_interval": 2.0,
    "nightly": "03:00",
    "max_attempts": 3,
    "stale_timeout": 3600.0,
    "retry_backoff": 30.0,
    "task_timeout": 3600.0,
    "retention_days": 30,
    "allow_wait_js": False,
    "ui_upload_dir": "",
    "ui_upload_roots": None,
}


@dataclass
class ModelEntry:
    key: str
    kind: str
    model: str
    provider: str = ""
    reasoning: bool = False
    url: str = ""
    token_env: str = ""
    note: str = ""

    @property
    def configured(self) -> bool:
        """模型名没填 = 没配；面板拦住派活，而不是跑到端点再 401。"""
        return bool(self.model.strip())

    def as_dict(self) -> Dict[str, Any]:
        return {"key": self.key, "kind": self.kind, "model": self.model,
                "provider": self.provider, "reasoning": self.reasoning,
                "url": self.url, "token_env": self.token_env,
                "configured": self.configured, "note": self.note}


@dataclass
class SkillEntry:
    name: str
    kind: str = "local"           # local | builtin | external
    path: str = ""
    tools: List[str] = field(default_factory=list)
    knowledge: List[str] = field(default_factory=list)
    description: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "path": self.path,
                "tools": list(self.tools), "knowledge": list(self.knowledge),
                "description": self.description}


@dataclass
class KnowledgeEntry:
    name: str
    kind: str = "dir"             # dir | library | db
    path: str = ""
    config: str = ""
    description: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "path": self.path,
                "config": self.config, "description": self.description,
                "exists": self.exists}

    @property
    def exists(self) -> Optional[bool]:
        """本地目录/文件能查到就给真假；library 走配置，不判存在。"""
        if self.kind in ("dir", "file", "db") and self.path:
            return Path(os.path.expandvars(self.path)).expanduser().exists()
        return None


@dataclass
class RoleEntry:
    name: str
    actions: List[str]
    agent: str = ""
    title: str = ""
    model: Optional[str] = None
    skills: List[str] = field(default_factory=list)
    knowledge: List[str] = field(default_factory=list)
    instances: int = 1
    description: str = ""
    #: 角色自报：想做啥 / 能做啥。只给编排选人参考，不授予派活权限——真正能接的
    #: 动作仍以 actions 与实际注册到 Hub 的 handler 为准。
    want_to_do: List[str] = field(default_factory=list)
    can_do: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "title": self.title, "actions": list(self.actions),
                "agent": self.agent, "model": self.model, "skills": list(self.skills),
                "knowledge": list(self.knowledge), "instances": self.instances,
                "description": self.description,
                "want_to_do": list(self.want_to_do),
                "can_do": list(self.can_do)}


@dataclass
class AgentEntry:
    id: str
    roles: List[str] = field(default_factory=list)
    manager: str = ""                 # 团队负责人（接收团队派活、往下拆）
    title: str = ""
    model: Optional[str] = None
    skills: List[str] = field(default_factory=list)
    knowledge: List[str] = field(default_factory=list)
    claim: Dict[str, Any] = field(default_factory=lambda: dict(CLAIM_DEFAULTS))
    endpoint: str = ""
    note: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "title": self.title, "roles": list(self.roles),
                "manager": self.manager,
                "model": self.model, "skills": list(self.skills),
                "knowledge": list(self.knowledge), "claim": dict(self.claim),
                "endpoint": self.endpoint, "note": self.note}


@dataclass
class TaskTemplate:
    id: str
    capability: str
    action: str
    title: str = ""
    agent: str = ""
    model_kind: str = ""              # 可选：judge | think，派活前校验模型类型
    params: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "title": self.title, "capability": self.capability,
                "action": self.action, "agent": self.agent,
                "model_kind": self.model_kind, "params": dict(self.params)}


@dataclass
class Profile:
    name: str
    title: str = ""
    mode: str = "panel"
    kind: str = ""                    # 给「游戏服/研究服」这类应用形态留的标签
    description: str = ""
    hub: Dict[str, Any] = field(default_factory=dict)
    #: 任务库（面板模式的持久化队列）：SQLite / MySQL，见 docs/PANEL.md
    task_queue: Dict[str, Any] = field(default_factory=dict)
    default_model: Optional[str] = None
    models: Dict[str, ModelEntry] = field(default_factory=dict)
    skills: Dict[str, SkillEntry] = field(default_factory=dict)
    knowledge: Dict[str, KnowledgeEntry] = field(default_factory=dict)
    roles: Dict[str, RoleEntry] = field(default_factory=dict)
    agents: Dict[str, AgentEntry] = field(default_factory=dict)
    tasks: List[TaskTemplate] = field(default_factory=list)
    source: str = ""
    overlay: str = ""
    warnings: List[str] = field(default_factory=list)

    # ---------- 解析后口径 ----------
    def effective_model_key(self, role: RoleEntry) -> Optional[str]:
        """role 级 → agent 级 → profile 默认；都空则 None。"""
        if role.model:
            return role.model
        agent = self.agents.get(role.agent)
        if agent and agent.model:
            return agent.model
        return self.default_model

    def effective_model(self, role: RoleEntry) -> Optional[ModelEntry]:
        key = self.effective_model_key(role)
        return self.models.get(key) if key else None

    def effective_skills(self, role: RoleEntry) -> List[str]:
        agent = self.agents.get(role.agent)
        out: List[str] = []
        for name in list((agent.skills if agent else [])) + list(role.skills):
            if name not in out:
                out.append(name)
        return out

    def effective_knowledge(self, role: RoleEntry) -> List[str]:
        """角色级在前，Agent 级次之，技能级最后；去重保序。"""
        agent = self.agents.get(role.agent)
        out: List[str] = []
        for name in (list(role.knowledge)
                     + list(agent.knowledge if agent else [])
                     + [k for s in self.effective_skills(role)
                        for k in self.skills.get(s, SkillEntry(s)).knowledge]):
            if name not in out:
                out.append(name)
        return out

    def deployable(self, role: RoleEntry) -> Dict[str, Any]:
        """能不能派活 + 不能的原因（面板置灰依据）。"""
        model = self.effective_model(role)
        key = self.effective_model_key(role)
        if model is None:
            reason = ("未绑定模型：角色、Agent、" + "profile 默认都没有指定 model"
                      if not key else f"模型档位 {key!r} 未登记")
            return {"ok": False, "code": "model_missing", "reason": reason,
                    "model_key": key, "model": None}
        if not model.configured:
            return {"ok": False, "code": "model_unconfigured",
                    "reason": f"模型档位 {model.key!r} 的 model 字段为空（端点/模型名没填）",
                    "model_key": model.key,
                    "model": {"key": model.key, "kind": model.kind}}
        return {"ok": True, "code": "ready", "reason": "",
                "model_key": model.key,
                "model": {"key": model.key, "kind": model.kind,
                          "model": model.model, "reasoning": model.reasoning}}

    def role_view(self, role: RoleEntry) -> Dict[str, Any]:
        d = role.as_dict()
        agent = self.agents.get(role.agent)
        d.update({
            "agent_title": agent.title if agent else "",
            "effective_model": (self.effective_model(role).as_dict()
                                if self.effective_model(role) else None),
            "effective_skills": self.effective_skills(role),
            "effective_knowledge": self.effective_knowledge(role),
            "deployable": self.deployable(role),
        })
        return d

    def counts(self) -> Dict[str, int]:
        return {
            "agents": len(self.agents),
            "roles": len(self.roles),
            "skills": len(self.skills),
            "knowledge": len(self.knowledge),
            "models": len(self.models),
            "judge_models": sum(1 for m in self.models.values() if m.kind == "judge"),
            "think_models": sum(1 for m in self.models.values() if m.kind == "think"),
            "tasks": len(self.tasks),
            "deployable_roles": sum(1 for r in self.roles.values()
                                    if self.deployable(r)["ok"]),
        }

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "title": self.title, "mode": self.mode,
            "kind": self.kind, "description": self.description,
            "hub": dict(self.hub), "default_model": self.default_model,
            "task_queue": _task_queue_view(self.task_queue),
            "models": [m.as_dict() for m in self.models.values()],
            "skills": [s.as_dict() for s in self.skills.values()],
            "knowledge": [k.as_dict() for k in self.knowledge.values()],
            "agents": [self.agent_view(a) for a in self.agents.values()],
            "roles": [self.role_view(r) for r in self.roles.values()],
            "tasks": [t.as_dict() for t in self.tasks],
            "counts": self.counts(),
            "warnings": list(self.warnings),
            "source": self.source, "overlay": self.overlay,
        }

    def agent_view(self, agent: AgentEntry) -> Dict[str, Any]:
        d = agent.as_dict()
        roles = [r for r in self.roles.values() if r.agent == agent.id]
        d.update({
            "role_count": len(roles),
            "role_views": [self.role_view(r) for r in roles],
            "deployable": bool(roles) and all(self.deployable(r)["ok"] for r in roles),
            "skills_resolved": [self.skills.get(s, SkillEntry(s)).as_dict()
                                for s in agent.skills],
            "knowledge_resolved": [self.knowledge.get(k, KnowledgeEntry(k)).as_dict()
                                   for k in agent.knowledge],
        })
        return d


# ---------------- 加载 ----------------

def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ProfileError(msg)


def _str_list(raw: Any, where: str) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    _require(isinstance(raw, list), f"{where} 应为列表")
    return [str(x) for x in raw]


def _parse_task_queue(raw: Any) -> Dict[str, Any]:
    """解析任务库配置；面板模式默认就有任务库，这里只调后端/并发/巡检。"""
    if raw is None:
        return dict(TASK_QUEUE_DEFAULTS)
    _require(isinstance(raw, dict), "task_queue 应为映射")
    cfg = dict(TASK_QUEUE_DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if v is not None})
    cfg.pop("enabled", None)
    _require(isinstance(cfg.get("ui_upload_dir"), str),
             "task_queue.ui_upload_dir 应为目录字符串")
    if cfg.get("ui_upload_roots") is not None:
        _require(isinstance(cfg["ui_upload_roots"], (list, tuple)),
                 "task_queue.ui_upload_roots 应为目录列表")
        _require(all(isinstance(x, str) for x in cfg["ui_upload_roots"]),
                 "task_queue.ui_upload_roots 的每一项都应为目录字符串")
        cfg["ui_upload_roots"] = list(cfg["ui_upload_roots"])
    _require(isinstance(cfg.get("allow_wait_js"), bool),
             "task_queue.allow_wait_js 应为 true / false")
    backend = str(cfg.get("backend") or "sqlite").strip().lower()
    _require(backend in ("sqlite", "mysql"), "task_queue.backend 只能是 sqlite / mysql")
    cfg["backend"] = backend
    table = str(cfg.get("table") or "ma_task_queue").strip()
    _require(table.replace("_", "").isalnum() and table[0].isalpha(),
             "task_queue.table 必须是合法表名（字母/数字/下划线，且以字母开头）")
    cfg["table"] = table
    def _num(key: str, default: Any, cast):
        value = cfg.get(key)
        return cast(default if value in (None, "") else value)

    try:
        cfg["concurrency"] = _num("concurrency", 10, int)
        cfg["port"] = _num("port", 3306, int)
        cfg["max_attempts"] = _num("max_attempts", 3, int)
        cfg["retention_days"] = _num("retention_days", 30, int)
    except (TypeError, ValueError):
        raise ProfileError("task_queue 的 concurrency/port/max_attempts 应为整数") from None
    _require(1 <= cfg["concurrency"] <= 100,
             "task_queue.concurrency 应在 1..100 之间")
    _require(1 <= cfg["port"] <= 65535, "task_queue.port 应在 1..65535 之间")
    _require(cfg["max_attempts"] >= 1, "task_queue.max_attempts 至少为 1")
    _require(cfg["retention_days"] >= 0,
             "task_queue.retention_days 不能小于 0（0 表示永久保留）")
    try:
        cfg["poll_interval"] = _num("poll_interval", 2.0, float)
        cfg["stale_timeout"] = _num("stale_timeout", 3600.0, float)
        cfg["retry_backoff"] = _num("retry_backoff", 30.0, float)
        cfg["task_timeout"] = _num("task_timeout", 3600.0, float)
    except (TypeError, ValueError):
        raise ProfileError(
            "task_queue 的 poll_interval/stale_timeout/retry_backoff/task_timeout 应为数字"
        ) from None
    _require(cfg["poll_interval"] > 0, "task_queue.poll_interval 应大于 0")
    nightly = cfg.get("nightly")
    if nightly is True:
        nightly = "03:00"
    elif nightly is False or nightly is None:
        nightly = ""
    nightly = str(nightly).strip()
    if nightly:
        parts = nightly.split(":")
        _require(len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit()
                 and 0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59,
                 "task_queue.nightly 应为 HH:MM（如 03:00），留空表示关闭夜间巡检")
        nightly = f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    cfg["nightly"] = nightly
    if backend == "sqlite":
        cfg["path"] = str(cfg.get("path") or "")
    else:
        _require(bool(str(cfg.get("host") or "").strip()),
                 "task_queue.backend=mysql 需要 host")
        _require(bool(str(cfg.get("database") or "").strip()),
                 "task_queue.backend=mysql 需要 database")
        _require(bool(str(cfg.get("user") or "").strip()),
                 "task_queue.backend=mysql 需要 user")
    return cfg


def _task_queue_view(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """对外视图：密码（含明文与环境变量值）永远不出现。"""
    out = {k: v for k, v in (cfg or {}).items() if k not in ("password",)}
    out["password_set"] = bool((cfg or {}).get("password") or
                               (cfg or {}).get("password_env"))
    return out


def load_profile(path: str, overlay: Optional[str] = None) -> Profile:
    """读 YAML（+ overlay）→ Profile；不合法直接 ProfileError，不静默降级。"""
    if yaml is None:  # pragma: no cover
        raise ProfileError("需要 PyYAML：pip install pyyaml")
    src = Path(path).expanduser()
    _require(src.exists(), f"profile 不存在：{src}")
    raw = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
    _require(isinstance(raw, dict), "profile 顶层应为映射")

    ov_path = _overlay_path(src, overlay)
    ov = {}
    if ov_path.exists():
        try:
            ov = json.loads(ov_path.read_text(encoding="utf-8")) or {}
        except ValueError as e:
            raise ProfileError(f"overlay 解析失败（{ov_path}）：{e}") from None
        _require(isinstance(ov, dict), "overlay 顶层应为映射")

    prof = _parse(raw, str(src))
    if ov:
        _apply_overlay(prof, ov)
        prof.overlay = str(ov_path)
    _validate(prof)
    return prof


def _overlay_path(src: Path, overlay: Optional[str]) -> Path:
    if overlay:
        return Path(overlay).expanduser()
    env = os.environ.get("MULTI_AGENT_PROFILE_OVERLAY")
    if env:
        return Path(env).expanduser()
    return src.with_suffix(".overlay.json")


def _parse(raw: Dict[str, Any], source: str) -> Profile:
    prof = Profile(
        name=str(raw.get("profile") or Path(source).stem),
        title=str(raw.get("title") or ""),
        mode=str(raw.get("mode") or "panel"),
        kind=str(raw.get("kind") or ""),
        description=str(raw.get("description") or ""),
        hub=dict(raw.get("hub") or {}),
        task_queue=_parse_task_queue(raw.get("task_queue")),
        default_model=(str(raw["default_model"]) if raw.get("default_model") else None),
        source=source,
    )

    models = raw.get("models") or {}
    _require(isinstance(models, dict), "models 应为映射（key → 档位）")
    for key, val in models.items():
        val = val or {}
        _require(isinstance(val, dict), f"models.{key} 应为映射")
        kind = str(val.get("kind") or "think").lower()
        _require(kind in MODEL_KINDS, f"models.{key}.kind 只能是 {'/'.join(MODEL_KINDS)}")
        prof.models[str(key)] = ModelEntry(
            key=str(key), kind=kind, model=str(val.get("model") or ""),
            provider=str(val.get("provider") or ""),
            reasoning=bool(val.get("reasoning", kind == "think")),
            url=str(val.get("url") or ""),
            token_env=str(val.get("token_env") or ""),
            note=str(val.get("note") or ""),
        )

    for item in raw.get("skills") or []:
        _require(isinstance(item, dict) and item.get("name"), "skills[] 每项要有 name")
        name = str(item["name"])
        prof.skills[name] = SkillEntry(
            name=name, kind=str(item.get("kind") or "local"),
            path=str(item.get("path") or ""),
            tools=_str_list(item.get("tools"), f"skills.{name}.tools"),
            knowledge=_str_list(item.get("knowledge"), f"skills.{name}.knowledge"),
            description=str(item.get("description") or ""),
        )

    for item in raw.get("knowledge") or []:
        _require(isinstance(item, dict) and item.get("name"), "knowledge[] 每项要有 name")
        name = str(item["name"])
        prof.knowledge[name] = KnowledgeEntry(
            name=name, kind=str(item.get("kind") or "dir"),
            path=str(item.get("path") or ""),
            config=str(item.get("config") or ""),
            description=str(item.get("description") or ""),
        )

    for item in raw.get("roles") or []:
        _require(isinstance(item, dict) and item.get("name"), "roles[] 每项要有 name")
        name = str(item["name"])
        actions = _str_list(item.get("actions"), f"roles.{name}.actions")
        _require(bool(actions), f"roles.{name}.actions 不能为空（Hub 按 capability/action 派活）")
        prof.roles[name] = RoleEntry(
            name=name, actions=actions, agent=str(item.get("agent") or ""),
            title=str(item.get("title") or name),
            model=(str(item["model"]) if item.get("model") else None),
            skills=_str_list(item.get("skills"), f"roles.{name}.skills"),
            knowledge=_str_list(item.get("knowledge"), f"roles.{name}.knowledge"),
            instances=int(item.get("instances") or 1),
            description=str(item.get("description") or ""),
            want_to_do=_str_list(item.get("want_to_do"), f"roles.{name}.want_to_do"),
            can_do=_str_list(item.get("can_do"), f"roles.{name}.can_do"),
        )

    for item in raw.get("agents") or []:
        _require(isinstance(item, dict) and item.get("id"), "agents[] 每项要有 id")
        aid = str(item["id"])
        claim = dict(CLAIM_DEFAULTS)
        claim.update({k: v for k, v in (item.get("claim") or {}).items() if v is not None})
        claim["capabilities"] = _str_list(claim.get("capabilities"),
                                          f"agents.{aid}.claim.capabilities")
        claim["enabled"] = bool(claim.get("enabled"))
        claim["max_inflight"] = max(1, int(claim.get("max_inflight") or 1))
        prof.agents[aid] = AgentEntry(
            id=aid, roles=_str_list(item.get("roles"), f"agents.{aid}.roles"),
            manager=str(item.get("manager") or ""),
            title=str(item.get("title") or aid),
            model=(str(item["model"]) if item.get("model") else None),
            skills=_str_list(item.get("skills"), f"agents.{aid}.skills"),
            knowledge=_str_list(item.get("knowledge"), f"agents.{aid}.knowledge"),
            claim=claim, endpoint=str(item.get("endpoint") or ""),
            note=str(item.get("note") or ""),
        )

    for item in raw.get("tasks") or []:
        _require(isinstance(item, dict) and item.get("id"), "tasks[] 每项要有 id")
        _require(item.get("capability") and item.get("action"),
                 f"tasks.{item['id']} 需要 capability 与 action")
        prof.tasks.append(TaskTemplate(
            id=str(item["id"]), capability=str(item["capability"]),
            action=str(item["action"]), title=str(item.get("title") or ""),
            agent=str(item.get("agent") or ""),
            model_kind=str(item.get("model_kind") or "").lower(),
            params=dict(item.get("params") or {}),
        ))
    return prof


def _apply_overlay(prof: Profile, ov: Dict[str, Any]) -> None:
    """overlay 只允许做四件事：改模型、加角色、加 Agent、改 Agent 绑模型/挂载。"""
    for key, val in (ov.get("models") or {}).items():
        base = prof.models.get(key)
        val = val or {}
        prof.models[str(key)] = ModelEntry(
            key=str(key),
            kind=str(val.get("kind") or (base.kind if base else "think")),
            model=str(val.get("model") if val.get("model") is not None
                      else (base.model if base else "")),
            provider=str(val.get("provider") or (base.provider if base else "")),
            reasoning=bool(val.get("reasoning", base.reasoning if base else True)),
            url=str(val.get("url") or (base.url if base else "")),
            token_env=str(val.get("token_env") or (base.token_env if base else "")),
            note=str(val.get("note") or (base.note if base else "")),
        )
    for item in ov.get("roles") or []:
        name = str(item.get("name") or "")
        if not name:
            continue
        base_role = prof.roles.get(name)
        actions = _str_list(item.get("actions"), f"overlay.roles.{name}.actions") \
            or (base_role.actions if base_role else [])
        prof.roles[name] = RoleEntry(
            name=name, actions=actions,
            agent=str(item.get("agent") or getattr(prof.roles.get(name), "agent", "")),
            title=str(item.get("title") or (prof.roles[name].title
                                            if name in prof.roles else name)),
            model=(str(item["model"]) if item.get("model")
                   else (prof.roles[name].model if name in prof.roles else None)),
            skills=_str_list(item.get("skills"), f"overlay.roles.{name}.skills"),
            knowledge=_str_list(item.get("knowledge"), f"overlay.roles.{name}.knowledge"),
            instances=int(item.get("instances") or 1),
            description=str(item.get("description") or ""),
            want_to_do=(_str_list(item.get("want_to_do"),
                                  f"overlay.roles.{name}.want_to_do")
                        if "want_to_do" in item else
                        (list(base_role.want_to_do) if base_role else [])),
            can_do=(_str_list(item.get("can_do"),
                              f"overlay.roles.{name}.can_do")
                    if "can_do" in item else
                    (list(base_role.can_do) if base_role else [])),
        )
    for item in ov.get("agents") or []:
        aid = str(item.get("id") or "")
        if not aid:
            continue
        base = prof.agents.get(aid)
        claim = dict(base.claim if base else CLAIM_DEFAULTS)
        claim.update(item.get("claim") or {})
        prof.agents[aid] = AgentEntry(
            id=aid,
            roles=_str_list(item.get("roles"), f"overlay.agents.{aid}.roles")
            or (base.roles if base else []),
            manager=str(item.get("manager") if item.get("manager") is not None
                        else (base.manager if base else "")),
            title=str(item.get("title") or (base.title if base else aid)),
            model=(str(item["model"]) if item.get("model") else (base.model if base else None)),
            skills=_str_list(item.get("skills"), f"overlay.agents.{aid}.skills")
            or (base.skills if base else []),
            knowledge=_str_list(item.get("knowledge"), f"overlay.agents.{aid}.knowledge")
            or (base.knowledge if base else []),
            claim=claim, endpoint=str(item.get("endpoint") or (base.endpoint if base else "")),
            note=str(item.get("note") or (base.note if base else "")),
        )


def _validate(prof: Profile) -> None:
    # 1) 引用存在
    for s in prof.skills.values():
        for k in s.knowledge:
            _require(k in prof.knowledge, f"技能 {s.name} 挂了未登记的知识库 {k!r}")
    for a in prof.agents.values():
        for r in a.roles:
            _require(r in prof.roles, f"Agent {a.id} 引用未登记的角色 {r!r}")
        for s in a.skills:
            _require(s in prof.skills, f"Agent {a.id} 引用未登记的技能 {s!r}")
        for k in a.knowledge:
            _require(k in prof.knowledge, f"Agent {a.id} 引用未登记的知识库 {k!r}")
        if a.model:
            _require(a.model in prof.models, f"Agent {a.id} 引用未登记的模型档位 {a.model!r}")
        if a.manager:
            _require(a.manager in prof.roles,
                     f"Agent {a.id} 的 manager {a.manager!r} 未在 roles 登记")
            _require(a.manager in a.roles,
                     f"Agent {a.id} 的 manager {a.manager!r} 不在自己的 roles 里")

    seen_owner: Dict[str, str] = {}
    for r in prof.roles.values():
        if r.agent:
            _require(r.agent in prof.agents, f"角色 {r.name} 归属未登记的 Agent {r.agent!r}")
        for s in r.skills:
            _require(s in prof.skills, f"角色 {r.name} 引用未登记的技能 {s!r}")
        for k in r.knowledge:
            _require(k in prof.knowledge, f"角色 {r.name} 引用未登记的知识库 {k!r}")
        if r.model:
            _require(r.model in prof.models, f"角色 {r.name} 引用未登记的模型档位 {r.model!r}")

    if prof.default_model:
        _require(prof.default_model in prof.models,
                 f"default_model {prof.default_model!r} 未在 models 登记")

    # 2) 角色归属唯一（一个角色只能属于一个 Agent）
    for a in prof.agents.values():
        for r in a.roles:
            owner = prof.roles[r].agent or a.id
            _require(owner == a.id,
                     f"角色 {r} 归属冲突：roles 里写的是 {owner!r}，又出现在 Agent {a.id!r} 的列表里")
            seen_owner[r] = a.id
    # 公司/部门 profile 本来就没有固定 Agent（角色是员工，从园区 Agent 资源池租用），
    # 不再把“未归属任何 Agent”当成问题刷警告。
    company_profile = str(getattr(prof, "kind", "") or "") in ("company", "park")
    # 不在任何 Agent 下的角色：能登记，但派活要靠 Hub 找席位 → 记 warning
    for r in prof.roles.values():
        if not r.agent and r.name not in seen_owner:
            if not company_profile:
                prof.warnings.append(f"角色 {r.name} 未归属任何 Agent（派活按 capability 在全 Hub 找）")
        elif not r.agent:
            r.agent = seen_owner[r.name]

    # 3) 重复角色名（YAML 里同名两次会被 dict 覆盖，这里补一条可读 warning）
    raw_roles = 0
    for r in prof.roles.values():
        raw_roles += 1
    if raw_roles != len(prof.roles):  # pragma: no cover - dict 已去重，仅防御
        prof.warnings.append("roles 中存在重名，已按后者覆盖")

    # 4) 任务模板的 capability 必须能对上某个已登记角色
    for t in prof.tasks:
        if t.capability not in prof.roles:
            prof.warnings.append(f"任务模板 {t.id} 的 capability {t.capability!r} 没有对应角色")
        if t.model_kind and t.model_kind not in MODEL_KINDS:
            raise ProfileError(f"任务模板 {t.id} 的 model_kind 只能是 {'/'.join(MODEL_KINDS)}")
        if t.agent and t.agent not in prof.agents:
            raise ProfileError(f"任务模板 {t.id} 指向未登记的 Agent {t.agent!r}")

    if not prof.agents and not company_profile:
        prof.warnings.append("profile 里没有 Agent：面板只能看清单，不能派活")
    if not prof.models:
        prof.warnings.append("profile 里没有模型档位：所有角色都会被判不可派活")
