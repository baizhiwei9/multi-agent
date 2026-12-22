"""团队模板目录：把 ``config/profiles/*.yaml`` 里的团队（如 debate_stock / meeting）
列成可接入的卡片，并生成各 Agent 运行时的出站接入命令。

「团队模板」只描述组织关系（角色、Agent、模型、任务模板）；真正上线还需要在
对应机器上启动 Agent 进程。不需要往 Hub 推绑定器文件：复制卡片里的
``multi-agent attach --preset <runtime> ...`` 在本机跑，它会出站注册、心跳、
长轮询任务并回传结果。

支持的运行时预设（``external.ATTACH_PRESETS``）：Claude Code / Codex /
OpenClaw（龙虾）/ Hermes / DSH（DeepSeek Harness）/ 自定义命令；每个 Agent 可以在
面板里分别选择并保存自定义命令。
"""
from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..external import ATTACH_PRESETS, resolve_attach_preset
from .profile import AgentEntry, Profile, ProfileError, load_profile

DEFAULT_HUB_URL = "http://127.0.0.1:8787"


def quote_command(argv: Sequence[str], *, token_env: str = "MULTI_AGENT_TOKEN") -> str:
    """把 argv 拼成可复制的 shell 命令；token 只引用环境变量，不写明文。"""
    out = " ".join(shlex.quote(str(x)) for x in argv)
    if token_env:
        out += f' --token "${token_env}"'
    return out


def _agent_model(prof: Profile, agent: AgentEntry):
    roles = [prof.roles[r] for r in agent.roles if r in prof.roles]
    for role in roles:
        model = prof.effective_model(role)
        if model is not None:
            return model
    key = agent.model or prof.default_model
    return prof.models.get(key) if key else None


def build_attach_command(prof: Profile, agent: AgentEntry, hub_url: str = "",
                         *, preset: str = "claude",
                         command: Optional[str] = None,
                         token_env: str = "MULTI_AGENT_TOKEN",
                         dsh_profile: str = "sdk") -> str:
    pid, meta = resolve_attach_preset(preset)
    cmd = (command if command is not None else meta.get("command", ""))
    if pid == "custom" and not str(cmd or "").strip():
        raise ValueError("自定义接入需要命令")
    url = (hub_url or str((prof.hub or {}).get("url") or "") or DEFAULT_HUB_URL).rstrip("/")
    argv: List[str] = ["multi-agent", "attach", "--hub", url,
                       "--id", agent.id, "--preset", pid]
    role_args: List[tuple] = []
    for name in agent.roles:
        role = prof.roles.get(name)
        if role is None or not role.actions:
            continue
        role_args.append((role.name, role.actions))
        argv += ["--role", f"{role.name}:{','.join(role.actions)}"]
    # 兼容只写了 roles[].agent 而没写 agents[].roles 的情况
    if not role_args:
        for role in prof.roles.values():
            if role.agent == agent.id and role.actions:
                argv += ["--role", f"{role.name}:{','.join(role.actions)}"]
    model = _agent_model(prof, agent)
    if model is not None and model.model:
        argv += ["--model", model.model]
        if model.kind:
            argv += ["--model-kind", model.kind]
    slots = max(1, int((agent.claim or {}).get("max_inflight") or 1))
    argv += ["--slots", str(slots), "--concurrency", str(slots)]
    if meta.get("backend") == "dsh" and command is None:
        argv += ["--dsh-profile", dsh_profile]
    elif str(cmd or "").strip():
        argv += ["--command", str(cmd)]
    return quote_command(argv, token_env=token_env)


def team_from_profile(prof: Profile, *, hub_url: str = "",
                      live_agents: Optional[Iterable[Dict[str, Any]]] = None,
                      registered: bool = False,
                      preset: str = "claude",
                      claude_command: str = "claude -p --output-format json",
                      agent_presets: Optional[Dict[str, str]] = None,
                      agent_commands: Optional[Dict[str, str]] = None,
                      token_env: str = "MULTI_AGENT_TOKEN") -> Dict[str, Any]:
    hub = (hub_url or str((prof.hub or {}).get("url") or "")
           or DEFAULT_HUB_URL).rstrip("/")
    live_by_id: Dict[str, Dict[str, Any]] = {}
    for row in live_agents or []:
        if isinstance(row, dict) and row.get("agent_id"):
            live_by_id[str(row["agent_id"])] = row
    roles = []
    for r in prof.roles.values():
        rv = prof.role_view(r)
        d = rv.get("deployable") or {}
        roles.append({
            "name": r.name, "title": r.title, "agent": r.agent,
            "actions": list(r.actions),
            "want_to_do": list(r.want_to_do), "can_do": list(r.can_do),
            "description": r.description,
            "model": rv.get("effective_model"),
            "deployable": bool(d.get("ok")),
            "deploy_reason": d.get("reason") or "",
        })
    try:
        default_preset, _ = resolve_attach_preset(preset)
    except ValueError:
        default_preset = "claude"
    presets_meta = [
        {"id": pid, "label": str(meta.get("label") or pid),
         "note": str(meta.get("note") or ""),
         "default_command": str(meta.get("command") or "")}
        for pid, meta in ATTACH_PRESETS.items()
    ]
    agents = []
    online = 0
    custom_map = dict(agent_commands or {})
    preset_map = dict(agent_presets or {})
    for a in prof.agents.values():
        live = live_by_id.get(a.id)
        alive = bool(live and live.get("alive"))
        if alive:
            online += 1
        model = _agent_model(prof, a)
        role_args = []
        for name in a.roles:
            role = prof.roles.get(name)
            if role and role.actions:
                role_args.append(f"{role.name}:{','.join(role.actions)}")
        agent_preset = default_preset
        if preset_map.get(a.id):
            try:
                agent_preset, _ = resolve_attach_preset(preset_map[a.id])
            except ValueError:
                agent_preset = default_preset
        custom_cmd = str(custom_map.get(a.id) or "").strip()
        attach_commands: Dict[str, str] = {}
        for pid in ATTACH_PRESETS:
            cmd_override: Optional[str] = None
            if pid == "claude" and claude_command and \
                    claude_command != ATTACH_PRESETS["claude"].get("command"):
                cmd_override = claude_command
            if pid == "custom":
                if not custom_cmd and agent_preset != "custom":
                    continue
                cmd_override = custom_cmd
                if not cmd_override:
                    continue
            try:
                attach_commands[pid] = build_attach_command(
                    prof, a, hub, preset=pid, command=cmd_override,
                    token_env=token_env)
            except ValueError:
                continue
        if agent_preset not in attach_commands:
            agent_preset = "claude" if "claude" in attach_commands else next(
                iter(attach_commands), "claude")
        agents.append({
            "id": a.id, "title": a.title, "roles": list(a.roles),
            "manager": a.manager,
            "model": a.model, "model_name": model.model if model else "",
            "model_kind": model.kind if model else "",
            "slots": max(1, int((a.claim or {}).get("max_inflight") or 1)),
            "registered": bool(live),
            "alive": alive,
            "in_use": int(live.get("in_use") or 0) if live else 0,
            "available_slots": int(live.get("available_slots") or 0) if live else 0,
            "role_args": role_args,
            "attach_preset": agent_preset,
            "attach_presets": presets_meta,
            "attach_commands": attach_commands,
            "custom_command": custom_cmd,
            "attach_command": attach_commands.get(agent_preset, ""),
        })
    return {
        "id": prof.name,
        "title": prof.title or prof.name,
        "description": prof.description,
        "profile_path": prof.source,
        "hub_url": hub,
        "counts": prof.counts(),
        "models": [m.as_dict() for m in prof.models.values()],
        "roles": roles,
        "agents": agents,
        "tasks": [t.as_dict() for t in prof.tasks],
        "registered": bool(registered),
        "online_agents": online,
        "total_agents": len(agents),
        "attach_presets": presets_meta,
    }


def discover_teams(profile_paths: Sequence[str], *,
                   hub_url: str = "",
                   live_agents: Optional[Iterable[Dict[str, Any]]] = None,
                   registered: Optional[Iterable[str]] = None,
                   preset: str = "claude",
                   claude_command: str = "claude -p --output-format json",
                   agent_presets: Optional[Dict[str, Dict[str, str]]] = None,
                   agent_commands: Optional[Dict[str, Dict[str, str]]] = None,
                   token_env: str = "MULTI_AGENT_TOKEN") -> List[Dict[str, Any]]:
    """逐个读取 profile 文件生成团队卡片；非法/重复文件跳过，不拦整页。"""
    reg = set(registered or ())
    teams: List[Dict[str, Any]] = []
    seen_files: set = set()
    seen_ids: set = set()
    for raw in profile_paths:
        path = Path(str(raw)).expanduser()
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen_files or not path.exists() or path.suffix.lower() not in (".yaml", ".yml"):
            continue
        seen_files.add(key)
        try:
            prof = load_profile(str(path))
        except ProfileError:
            continue
        if prof.name in seen_ids:
            continue
        seen_ids.add(prof.name)
        teams.append(team_from_profile(
            prof, hub_url=hub_url, live_agents=live_agents,
            registered=prof.name in reg, preset=preset,
            claude_command=claude_command,
            agent_presets=(agent_presets or {}).get(prof.name),
            agent_commands=(agent_commands or {}).get(prof.name),
            token_env=token_env))
    return teams


def sibling_profile_paths(profile_path: str) -> List[str]:
    """同一 profiles 目录下的全部 YAML，让单应用面板也能看到其它团队模板。"""
    src = Path(str(profile_path)).expanduser()
    parent = src.parent
    paths: List[Path] = []
    if parent.exists():
        paths += sorted(parent.glob("*.yaml")) + sorted(parent.glob("*.yml"))
    if src not in paths:
        paths.insert(0, src)
    return [str(p) for p in paths]
