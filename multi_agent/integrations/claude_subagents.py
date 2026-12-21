"""Claude Code subagent 适配：把 multi-agent 角色/能力绑定到 Claude Code 子代理。

现有 `AgentRuntime` 的多实例是「多个绑角色的进程」，不是 Claude Code 的
`.claude/agents` 子代理；DSH 侧的 role worker 也只认 DSH。本模块补上 Claude Code：

1. `definitions_from_roles` / `code_review_definitions`
   把 capability/action 角色表转成 Claude Code subagent 定义（`.claude/agents/*.md`
   或 `claude --agents <json>`）。
2. `ClaudeSubagentRunner`
   用 `claude -p --output-format json --agent <name> --agents <json>` 无交互启动一个
   独立子代理会话，stdin 传任务、stdout 解析 JSON 结果；不绕过权限、失败明确返回。
3. `SubagentBridge`
   一个 **lead 角色**（`lead/delegate`）把任务列表扇出到多个 capability，每个
   capability 在各自不同的 Claude Code subagent 进程里并发跑；子能力也可直接挂到 Hub
   （`reviewer/plan`、`tester/run` …），此时返回的仍是子代理的原始结果对象。
4. `local_action` / `exec` CLI
   给 code-review 这类已有确定性实现的能力提供子代理侧执行入口：
   `python -m multi_agent.integrations.claude_subagents exec ...`。

边界：subagent 定义中不写凭据；命令用参数列表（无 shell）；默认不传
`--dangerously-skip-permissions`，权限由调用方通过 `allowed_tools` /
`permission_mode` 显式配置。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

_AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PERMISSION_MODES = {"acceptEdits", "auto", "bypassPermissions", "manual",
                     "dontAsk", "plan"}
_PERMISSION_PROMPTS = {"host", "none"}

#: code-review 角色的 Claude Code 子代理工具集（只读/执行确定性 CLI 所需）。
CODE_REVIEW_TOOLS: Tuple[str, ...] = ("Read", "Grep", "Glob", "Bash")


def _slugify_agent_name(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text)
    slug = re.sub(r"-+", "-", slug).strip("-")
    if not slug:
        slug = "agent"
    if len(slug) > 64:
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
        slug = (slug[:55].rstrip("-") + "-" + digest)[:64]
    return slug


def _normalize_tools(raw: Any) -> Optional[Tuple[str, ...]]:
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [x.strip() for x in re.split(r"[,\n]", raw) if x.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        raise ValueError(f"tools 必须是字符串或字符串列表，当前 {type(raw).__name__}")
    for item in items:
        if "\n" in item or "\r" in item:
            raise ValueError("tools 里不能包含换行")
    return tuple(items) or None


def _normalize_role(role: Any) -> Dict[str, Any]:
    if isinstance(role, Mapping):
        name = role.get("name")
        actions = role.get("actions")
        description = role.get("description") or ""
    else:
        name = getattr(role, "name", None)
        actions = getattr(role, "actions", None)
        description = getattr(role, "description", "")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"角色 name 必须是非空字符串：{role!r}")
    if isinstance(actions, str):
        actions = [a.strip() for a in actions.split(",")]
    if not isinstance(actions, (list, tuple)) or not actions:
        raise ValueError(f"角色 {name} 的 actions 必须是非空列表")
    clean_actions = []
    for action in actions:
        if not isinstance(action, str) or not action.strip():
            raise ValueError(f"角色 {name} 的 action 必须是非空字符串")
        clean_actions.append(action.strip())
    return {
        "name": name.strip(),
        "actions": clean_actions,
        "description": str(description or ""),
        "instances": int(getattr(role, "instances", 1) if not isinstance(role, Mapping)
                         else role.get("instances", 1)),
    }


def _normalize_roles(roles: Iterable[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for role in roles or ():
        item = _normalize_role(role)
        if item["name"] in seen:
            raise ValueError(f"角色重名：{item['name']}")
        seen.add(item["name"])
        out.append(item)
    if not out:
        raise ValueError("roles 不能为空")
    return out


def _default_role_prompt(capability: str, actions: Sequence[str],
                         description: str, suffix: str = "",
                         platform: str = "Claude Code") -> str:
    lines = [
        f"你是 multi-agent 平台的 {platform} 子代理，角色 capability = `{capability}`。",
        f"角色说明：{description.strip()}" if description.strip() else "角色说明：无。",
        f"可用动作：{', '.join(actions)}。",
        "",
        "主代理会把一个 JSON 任务（含 capability、action、params）交给你。",
        "只处理分配给你的这一个能力/动作；不要冒充其他角色，不要修改不属于本任务的仓库。",
        "最终回复必须是一个合法 JSON 值（不要 Markdown 代码围栏或额外解释）；",
        "失败时如实返回 {\"ok\": false, \"error\": \"...\"}，不要假装成功。",
    ]
    if suffix.strip():
        lines.extend(["", suffix.strip()])
    return "\n".join(lines)


def _redact_cmd(cmd: Sequence[str]) -> List[str]:
    """去掉 --mcp-config 的内联 JSON（可能含 env/token），避免泄进日志回执。"""
    out: List[str] = []
    redact_next = False
    for arg in cmd:
        text = str(arg)
        if redact_next:
            out.append("<redacted>")
            redact_next = False
            continue
        if text == "--mcp-config":
            out.append(text)
            redact_next = True
            continue
        if text.startswith("--mcp-config="):
            out.append("--mcp-config=<redacted>")
            continue
        out.append(text)
    return out


@dataclass(frozen=True)
class SubagentDefinition:
    """一个 Claude Code subagent 的完整定义（可写 `.claude/agents/<name>.md`）。"""

    name: str
    description: str
    prompt: str
    capabilities: Tuple[str, ...] = ()
    actions: Tuple[str, ...] = ()
    tools: Optional[Tuple[str, ...]] = None
    model: Optional[str] = None
    output_schema: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _AGENT_NAME_RE.match(self.name):
            raise ValueError(
                f"Claude subagent 名不合法：{self.name!r}（只允许小写字母/数字/连字符，"
                "以字母或数字开头，最长 64 字符）")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError(f"subagent {self.name} 缺少 description")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError(f"subagent {self.name} 缺少 prompt")
        tools = _normalize_tools(self.tools)
        object.__setattr__(self, "tools", tools)
        if self.model is not None:
            if not isinstance(self.model, str) or not self.model.strip():
                raise ValueError(f"subagent {self.name} 的 model 必须是非空字符串")
            model = self.model.strip()
            if "\n" in model or "\r" in model:
                raise ValueError(f"subagent {self.name} 的 model 不能包含换行")
            object.__setattr__(self, "model", model)
        if self.output_schema is not None and not isinstance(self.output_schema, Mapping):
            raise ValueError(f"subagent {self.name} 的 output_schema 必须是对象")

    def cli_dict(self) -> Dict[str, Any]:
        """转成 `claude --agents <json>` 单条定义（只含 CLI 认识的字段）。"""
        data: Dict[str, Any] = {
            "description": self.description,
            "prompt": self.prompt,
        }
        if self.tools:
            data["tools"] = list(self.tools)
        if self.model:
            data["model"] = self.model
        return data

    def to_markdown(self) -> str:
        """转成 `.claude/agents/<name>.md` 文本。"""
        lines = [
            "---",
            f"name: {self.name}",
            f"description: {json.dumps(self.description, ensure_ascii=False)}",
        ]
        if self.tools:
            lines.append("tools: " + ", ".join(self.tools))
        if self.model:
            lines.append(f"model: {self.model}")
        lines.extend(["---", "", self.prompt.rstrip(), ""])
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "prompt": self.prompt,
            "capabilities": list(self.capabilities),
            "actions": list(self.actions),
            "tools": list(self.tools) if self.tools else None,
            "model": self.model,
            "output_schema": dict(self.output_schema) if self.output_schema else None,
        }


def definitions_from_roles(roles: Iterable[Any], *, tools: Any = None,
                           model: Optional[str] = None,
                           prompt_suffixes: Optional[Mapping[str, str]] = None,
                           tools_by_capability: Optional[Mapping[str, Any]] = None,
                           model_by_capability: Optional[Mapping[str, Optional[str]]] = None,
                           name_map: Optional[Mapping[str, str]] = None,
                           output_schema: Optional[Mapping[str, Any]] = None,
                           platform: str = "Claude Code",
                           ) -> List[SubagentDefinition]:
    """把 multi-agent 角色表转成 Claude Code subagent 定义（一能力一子代理）。"""
    normalized = _normalize_roles(roles)
    suffixes = dict(prompt_suffixes or {})
    tools_map = dict(tools_by_capability or {})
    model_map = dict(model_by_capability or {})
    names = dict(name_map or {})
    defs: List[SubagentDefinition] = []
    used_names = set()
    for role in normalized:
        cap = role["name"]
        agent_name = names.get(cap) or _slugify_agent_name(cap)
        if not _AGENT_NAME_RE.match(agent_name):
            raise ValueError(f"角色 {cap} 映射出的 subagent 名不合法：{agent_name!r}")
        if agent_name in used_names:
            raise ValueError(f"多个角色映射到同一个 subagent 名：{agent_name!r}")
        used_names.add(agent_name)
        cap_tools = tools_map.get(cap, tools)
        cap_model = model_map.get(cap, model)
        desc = role["description"] or f"multi-agent 角色 {cap}"
        prompt = _default_role_prompt(cap, role["actions"], role["description"],
                                      suffixes.get(cap, ""), platform=platform)
        defs.append(SubagentDefinition(
            name=agent_name,
            description=desc,
            prompt=prompt,
            capabilities=(cap,),
            actions=tuple(role["actions"]),
            tools=_normalize_tools(cap_tools),
            model=cap_model,
            output_schema=dict(output_schema) if output_schema else None,
        ))
    return defs


def cli_agents_json(definitions: Iterable[SubagentDefinition]) -> Dict[str, Dict[str, Any]]:
    """多个定义 → `--agents` JSON 对象（键是子代理名）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for defn in definitions:
        if defn.name in out:
            raise ValueError(f"subagent 重名：{defn.name}")
        out[defn.name] = defn.cli_dict()
    return out


def write_agent_files(definitions: Iterable[SubagentDefinition], target_dir: Any,
                      *, overwrite: bool = False) -> Dict[str, Any]:
    """把定义写到 `.claude/agents/<name>.md`；有冲突先整体失败，不留半截。"""
    defs = list(definitions)
    if not defs:
        raise ValueError("没有可写入的 subagent 定义")
    seen = set()
    for defn in defs:
        if defn.name in seen:
            raise ValueError(f"subagent 重名：{defn.name}")
        seen.add(defn.name)
    root = Path(target_dir)
    resolved_root = root.resolve()
    conflicts: List[str] = []
    planned: List[Tuple[Path, str, bool]] = []
    for defn in defs:
        if not _AGENT_NAME_RE.match(defn.name):
            raise ValueError(f"subagent 名不合法：{defn.name!r}")
        path = (root / f"{defn.name}.md")
        resolved = path.resolve()
        if resolved_root not in resolved.parents:
            raise ValueError(f"subagent 路径越界：{defn.name!r}")
        content = defn.to_markdown()
        existed = resolved.exists()
        if existed:
            old = resolved.read_text(encoding="utf-8", errors="replace")
            if old == content:
                planned.append((resolved, content, True))
                continue
            if not overwrite:
                conflicts.append(str(resolved))
                continue
        planned.append((resolved, content, False))
    if conflicts:
        raise FileExistsError(
            "这些 subagent 文件已存在且内容不同（加 --overwrite 才覆盖）：" +
            ", ".join(conflicts))
    resolved_root.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    unchanged: List[str] = []
    files: List[str] = []
    for path, content, same in planned:
        if same:
            unchanged.append(str(path))
        else:
            tmp = path.with_suffix(".md.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(str(tmp), str(path))
            written.append(str(path))
        files.append(str(path))
    return {"ok": True, "dir": str(resolved_root), "files": files,
            "written": written, "unchanged": unchanged}


def _tail(text: Any, limit: int = 1000) -> str:
    return str(text or "")[-limit:]


def _parse_cli_json(stdout: str) -> Optional[Dict[str, Any]]:
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    # 兼容 stdout 前后偶尔混入非 JSON 行：从后往前找一行 JSON 对象
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _parse_result_payload(result: Any, *, strict_json: bool) -> Tuple[bool, Any, str]:
    """解析 Claude subagent 的 result 字段：优先原样 JSON，其次围栏 JSON。"""
    if isinstance(result, (dict, list, bool, int, float)):
        return True, result, ""
    if result is None:
        return False, None, "empty_output"
    if not isinstance(result, str):
        return True, result, ""
    text = result.strip()
    if not text:
        return False, None, "empty_output"
    try:
        return True, json.loads(text), ""
    except ValueError:
        pass
    fenced = re.search(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", text, re.S)
    if fenced:
        try:
            return True, json.loads(fenced.group(1)), ""
        except ValueError:
            pass
    if strict_json:
        return False, None, "invalid_json"
    return True, text, ""


class ClaudeSubagentRunner:
    """用 Claude Code CLI 无交互跑一个 subagent，返回结构化结果。

    `definitions` 给出每个 subagent 的定义；调用内置 subagent（如 `Explore` /
    `general-purpose`）时可不给定义，命令只用 `--agent <name>`。
    """

    def __init__(self, definitions: Optional[Iterable[SubagentDefinition]] = None,
                 *, command: Any = "claude", cwd: Any = None,
                 model: Optional[str] = None, allowed_tools: Any = None,
                 disallowed_tools: Any = None, permission_mode: Optional[str] = None,
                 permission_prompts: Optional[str] = "none",
                 mcp_config: Any = None, strict_mcp_config: bool = False,
                 add_dirs: Optional[Sequence[Any]] = None,
                 timeout_s: float = 300.0, max_budget_usd: Optional[float] = None,
                 extra_args: Optional[Sequence[str]] = None,
                 env: Optional[Mapping[str, str]] = None,
                 strict_json: bool = True):
        if isinstance(command, str):
            self.command = shlex.split(command)
        else:
            self.command = [str(x) for x in command]
        if not self.command:
            raise ValueError("claude 命令不能为空")
        self.cwd = str(cwd) if cwd is not None else None
        if self.cwd and not Path(self.cwd).is_dir():
            raise ValueError(f"cwd 不存在或不是目录：{self.cwd}")
        self.model = model
        self.allowed_tools = _normalize_tools(allowed_tools)
        self.disallowed_tools = _normalize_tools(disallowed_tools)
        if permission_mode is not None and permission_mode not in _PERMISSION_MODES:
            raise ValueError(f"未知 permission_mode：{permission_mode!r}，"
                             f"可用：{sorted(_PERMISSION_MODES)}")
        if (permission_prompts is not None
                and permission_prompts not in _PERMISSION_PROMPTS):
            raise ValueError(f"未知 permission_prompts：{permission_prompts!r}，"
                             f"可用：{sorted(_PERMISSION_PROMPTS)}")
        self.permission_mode = permission_mode
        self.permission_prompts = permission_prompts
        self.mcp_config = mcp_config
        self.strict_mcp_config = bool(strict_mcp_config)
        self.add_dirs = [str(x) for x in (add_dirs or ())]
        self.timeout_s = max(0.1, float(timeout_s))
        self.max_budget_usd = max_budget_usd
        self.extra_args = [str(x) for x in (extra_args or ())]
        self.env = dict(env or {})
        self.strict_json = bool(strict_json)
        self.definitions: Dict[str, SubagentDefinition] = {}
        for defn in definitions or ():
            if defn.name in self.definitions:
                raise ValueError(f"subagent 重名：{defn.name}")
            self.definitions[defn.name] = defn

    def build_command(self, agent: str, *, definition: Optional[SubagentDefinition] = None,
                      model: Optional[str] = None,
                      json_schema: Optional[Mapping[str, Any]] = None,
                      extra_args: Optional[Sequence[str]] = None) -> List[str]:
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError("agent 名不能为空")
        if definition is None:
            definition = self.definitions.get(agent)
        cmd = [*self.command, "-p", "--output-format", "json",
               "--no-session-persistence", "--agent", agent]
        if definition is not None:
            if definition.name != agent:
                raise ValueError(f"定义名 {definition.name!r} 与 --agent {agent!r} 不一致")
            cmd.extend(["--agents", json.dumps(
                {agent: definition.cli_dict()}, ensure_ascii=False)])
        chosen_model = model or self.model or (definition.model if definition else None)
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if self.allowed_tools:
            cmd.extend(["--allowedTools", ",".join(self.allowed_tools)])
        if self.disallowed_tools:
            cmd.extend(["--disallowedTools", ",".join(self.disallowed_tools)])
        if self.permission_mode:
            cmd.extend(["--permission-mode", self.permission_mode])
        if self.permission_prompts is not None:
            cmd.extend(["--permission-prompts", self.permission_prompts])
        if self.mcp_config is not None:
            if isinstance(self.mcp_config, Mapping):
                cfg = json.dumps(self.mcp_config, ensure_ascii=False)
                cmd.extend(["--mcp-config", cfg])
            elif isinstance(self.mcp_config, (list, tuple)):
                cmd.append("--mcp-config")
                for item in self.mcp_config:
                    cmd.append(json.dumps(item, ensure_ascii=False)
                               if isinstance(item, Mapping) else str(item))
            else:
                cmd.extend(["--mcp-config", str(self.mcp_config)])
        if self.strict_mcp_config:
            cmd.append("--strict-mcp-config")
        if self.add_dirs:
            cmd.append("--add-dir")
            cmd.extend(self.add_dirs)
        if self.max_budget_usd is not None:
            cmd.extend(["--max-budget-usd", str(self.max_budget_usd)])
        schema = json_schema
        if schema is None and definition is not None:
            schema = definition.output_schema
        if schema is not None:
            cmd.extend(["--json-schema", json.dumps(dict(schema), ensure_ascii=False)])
        cmd.extend(self.extra_args)
        cmd.extend(str(x) for x in (extra_args or ()))
        return cmd

    def run(self, agent: str, prompt: str, *,
            definition: Optional[SubagentDefinition] = None,
            cwd: Any = None, timeout_s: Optional[float] = None,
            json_schema: Optional[Mapping[str, Any]] = None,
            extra_args: Optional[Sequence[str]] = None,
            strict_json: Optional[bool] = None) -> Dict[str, Any]:
        """执行一个 Claude Code 子代理；任何失败都返回 `{ok: False, error: ...}`。"""
        if not isinstance(prompt, str) or not prompt.strip():
            return {"ok": False, "subagent": agent, "error": "empty_prompt"}
        run_cwd = str(cwd) if cwd is not None else self.cwd
        if run_cwd and not Path(run_cwd).is_dir():
            return {"ok": False, "subagent": agent, "error": "cwd_missing",
                    "detail": run_cwd}
        try:
            cmd = self.build_command(agent, definition=definition, json_schema=json_schema,
                                     extra_args=extra_args)
        except ValueError as exc:
            return {"ok": False, "subagent": agent, "error": "bad_command",
                    "detail": str(exc)}
        timeout = self.timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        env = os.environ.copy()
        env.update(self.env)
        # 子代理的 Bash 工具要能 `python -m multi_agent.integrations.claude_subagents`：
        # 把当前 multi-agent 仓库根目录前置到 PYTHONPATH（保留调用方已有值）。
        repo_root = str(Path(__file__).resolve().parents[2])
        old_pp = env.get("PYTHONPATH", "")
        parts = [p for p in old_pp.split(os.pathsep) if p]
        if repo_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([repo_root, *parts])
        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, cwd=run_cwd or None, env=env,
            )
        except FileNotFoundError as exc:
            return {"ok": False, "subagent": agent, "error": "claude_not_found",
                    "detail": str(exc), "duration_ms": int((time.time() - t0) * 1000)}
        except subprocess.TimeoutExpired:
            return {"ok": False, "subagent": agent, "error": "timeout",
                    "detail": f"timeout {timeout:.1f}s",
                    "duration_ms": int((time.time() - t0) * 1000),
                    "cmd": _redact_cmd(cmd)}
        except OSError as exc:
            return {"ok": False, "subagent": agent, "error": "exec_failed",
                    "detail": str(exc), "duration_ms": int((time.time() - t0) * 1000)}
        duration_ms = int((time.time() - t0) * 1000)
        envelope = _parse_cli_json(proc.stdout)
        if envelope is None:
            return {
                "ok": False, "subagent": agent, "error": "bad_output",
                "detail": f"claude stdout 不是 JSON（rc={proc.returncode}）："
                          f"{_tail(proc.stdout)}",
                "stderr_tail": _tail(proc.stderr),
                "returncode": proc.returncode, "duration_ms": duration_ms,
            }
        meta = {
            "session_id": envelope.get("session_id"),
            "subtype": envelope.get("subtype"),
            "num_turns": envelope.get("num_turns"),
            "total_cost_usd": envelope.get("total_cost_usd"),
            "returncode": proc.returncode,
            "duration_ms": duration_ms,
        }
        if proc.returncode != 0:
            return {"ok": False, "subagent": agent, "error": "nonzero_exit",
                    "detail": _tail(envelope.get("result") or envelope.get("error")),
                    "stderr_tail": _tail(proc.stderr), **meta}
        if envelope.get("is_error"):
            return {"ok": False, "subagent": agent, "error": "subagent_error",
                    "detail": _tail(envelope.get("result") or envelope.get("subtype")),
                    "stderr_tail": _tail(proc.stderr), **meta}
        result = envelope.get("structured_output")
        if result is None:
            result = envelope.get("result")
        ok_json, output, err = _parse_result_payload(
            result, strict_json=self.strict_json if strict_json is None else strict_json)
        if not ok_json:
            return {"ok": False, "subagent": agent, "error": err,
                    "detail": _tail(result), "stderr_tail": _tail(proc.stderr), **meta}
        return {"ok": True, "subagent": agent, "output": output, **meta}


def local_action(capability: str, action: str, params: Optional[Dict[str, Any]] = None
                 ) -> Dict[str, Any]:
    """子代理侧执行的确定性能力实现（让 Claude subagent 只做编排/判断不重造引擎）。"""
    params = params or {}
    if not isinstance(params, dict):
        return {"ok": False, "error": "bad_params", "detail": "params 必须是 JSON 对象"}
    try:
        if capability == "reviewer":
            from . import code_review
            try:
                return code_review.run_action(action, params)
            except ValueError as exc:
                return {"ok": False, "error": "unknown_action", "detail": str(exc)}
        if capability == "tester":
            if action == "run":
                from . import repo_tests
                return repo_tests.run(params)
            from . import release_test
            try:
                return release_test.run_action(action, params)
            except ValueError as exc:
                return {"ok": False, "error": "unknown_action", "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 作为子代理结果原样回传
        return {"ok": False, "error": "local_action_failed",
                "detail": f"{type(exc).__name__}: {exc}"}
    return {"ok": False, "error": "unknown_local_capability",
            "detail": f"没有本地实现：{capability}/{action}"}


def _code_review_suffix(capability: str) -> str:
    boundary = ("- 评审只读：不改目标仓库、不联网。" if capability == "reviewer"
                else "- 只在 params.repo_root 内运行测试；不改目标仓库、不联网。")
    return (
        "## 执行方式（确定性能力）\n"
        "不要手写/猜测结果；把当前任务 JSON 里的 `params` 通过 stdin 交给确定性实现，"
        "并把它 stdout 的 JSON 原样作为最终答案：\n\n"
        f"    python -m multi_agent.integrations.claude_subagents exec "
        f"--capability {capability} --action <action> --params-file - --json\n\n"
        f"{boundary}\n"
        "- 命令 stdout 是 JSON；即使结果里 `ok=false` 也要原样返回那个 JSON，不要重试编造。\n"
        "- 若 `python` 不存在改用 `python3`；若提示找不到 multi_agent，"
        "把 PYTHONPATH 指向 multi-agent 仓库根目录后重试一次。"
    )


def code_review_definitions(*, tools: Any = CODE_REVIEW_TOOLS,
                            model: Optional[str] = None
                            ) -> List[SubagentDefinition]:
    """代码评审/测试角色对应的 Claude Code 子代理定义。"""
    roles = [
        {"name": "reviewer",
         "actions": ["plan", "review_group", "merge", "review"],
         "description": "评审员：只审本次变更集（plan → review_group → merge），默认 0 token"},
        {"name": "tester", "actions": ["run"],
         "description": "测试执行官：在目标仓库里运行项目自带测试并返回结构化结果"},
    ]
    return definitions_from_roles(
        roles, tools=tools, model=model,
        name_map={"reviewer": "code-reviewer", "tester": "code-tester"},
        prompt_suffixes={"reviewer": _code_review_suffix("reviewer"),
                         "tester": _code_review_suffix("tester")},
    )


class SubagentBridge:
    """Hub 角色 ↔ Claude Code subagent 桥。

    - 每个子能力注册一个 Hub handler；收到任务后调用对应 subagent，返回子代理输出。
    - 可选 `lead` 角色：`lead/delegate` 接收 `{"tasks": [{"capability","action","params"}]}`，
      并发扇出到不同子代理（每个任务一个独立 Claude Code 子代理会话）。
    """

    def __init__(self, roles: Iterable[Any], *,
                 definitions: Optional[Sequence[SubagentDefinition]] = None,
                 runner: Optional[Any] = None, lead: Any = None,
                 cwd: Any = None, max_workers: int = 4, max_tasks: int = 32,
                 max_prompt_chars: int = 200_000,
                 prompt_prefix: str = "",
                 runner_kwargs: Optional[Mapping[str, Any]] = None,
                 platform: str = "Claude Code"):
        self.roles = _normalize_roles(roles)
        self.role_map = {r["name"]: r for r in self.roles}
        self.max_workers = max(1, int(max_workers))
        self.max_tasks = max(1, int(max_tasks))
        self.max_prompt_chars = max(1000, int(max_prompt_chars))
        self.prompt_prefix = str(prompt_prefix or "")
        self.platform = str(platform or "Claude Code")
        self.definitions = list(definitions) if definitions is not None else \
            definitions_from_roles(self.roles)
        if not self.definitions:
            raise ValueError("definitions 不能为空")
        self._defs_by_name: Dict[str, SubagentDefinition] = {}
        for defn in self.definitions:
            if not isinstance(defn, SubagentDefinition):
                raise ValueError("definitions 里必须是 SubagentDefinition")
            if defn.name in self._defs_by_name:
                raise ValueError(f"subagent 重名：{defn.name}")
            self._defs_by_name[defn.name] = defn
        self._cap_def: Dict[str, SubagentDefinition] = {}
        for role in self.roles:
            cap = role["name"]
            candidates = [d for d in self.definitions if cap in d.capabilities]
            if not candidates:
                slug = _slugify_agent_name(cap)
                if slug in self._defs_by_name:
                    candidates = [self._defs_by_name[slug]]
            if len(candidates) != 1:
                raise ValueError(
                    f"角色 {cap} 需要且只能绑定一个 subagent，找到 {len(candidates)} 个")
            self._cap_def[cap] = candidates[0]
        self.runner = runner
        if self.runner is None:
            kwargs = dict(runner_kwargs or {})
            if cwd is not None:
                kwargs.setdefault("cwd", cwd)
            self.runner = ClaudeSubagentRunner(self.definitions, **kwargs)
        self.lead_name: Optional[str] = None
        self.lead_capabilities: List[str] = []
        self.lead_description = ""
        if lead is not None:
            self._setup_lead(lead)

    def _setup_lead(self, lead: Any) -> None:
        if lead is True:
            raw: Dict[str, Any] = {}
        elif isinstance(lead, Mapping):
            raw = dict(lead)
        else:
            raw = {
                "name": getattr(lead, "name", None),
                "actions": getattr(lead, "actions", None),
                "description": getattr(lead, "description", ""),
                "capabilities": getattr(lead, "capabilities", None),
            }
        name = str(raw.get("name") or "lead").strip()
        if not name:
            raise ValueError("lead.name 不能为空")
        if name in self.role_map:
            raise ValueError(f"lead 角色名与子能力重名：{name}")
        actions = raw.get("actions")
        if actions is not None:
            if isinstance(actions, str):
                actions = [a.strip() for a in actions.split(",") if a.strip()]
            if list(actions) != ["delegate"]:
                raise ValueError("lead 角色目前只支持 actions=['delegate']")
        caps = raw.get("capabilities") or raw.get("capability")
        if isinstance(caps, str):
            caps = [caps]
        if not caps:
            caps = [r["name"] for r in self.roles]
        clean_caps: List[str] = []
        for cap in caps:
            if cap not in self.role_map:
                raise ValueError(f"lead 绑定了不存在的 capability：{cap!r}")
            if cap not in clean_caps:
                clean_caps.append(cap)
        if not clean_caps:
            raise ValueError("lead 至少要绑定一个 capability")
        self.lead_name = name
        self.lead_capabilities = clean_caps
        self.lead_description = str(
            raw.get("description") or
            f"总控角色：lead/delegate 把一个请求扇出到多个能力对应的 "
            f"{self.platform} 子代理并发执行")

    def manifests(self) -> List[Dict[str, Any]]:
        """可直接传给 AgentRuntime(...) 的 roles 清单。"""
        out = [{"name": r["name"], "actions": list(r["actions"]),
                "description": r["description"]} for r in self.roles]
        if self.lead_name:
            out.append({"name": self.lead_name, "actions": ["delegate"],
                        "description": self.lead_description})
        return out

    def _build_task_prompt(self, defn: SubagentDefinition, task: Dict[str, Any]) -> str:
        body = json.dumps(task, ensure_ascii=False, indent=2)
        parts = []
        if self.prompt_prefix.strip():
            parts.append(self.prompt_prefix.strip())
        parts.append(defn.prompt.rstrip())
        parts.append("只返回一个合法 JSON 值。")
        parts.append("## 当前任务\n" + body)
        return "\n\n".join(parts)

    def _invoke(self, capability: str, action: str, params: Any,
                ctx: Optional[Dict[str, Any]] = None,
                instruction: Optional[str] = None) -> Dict[str, Any]:
        role = self.role_map.get(capability)
        if role is None:
            return {"ok": False, "capability": capability, "action": action,
                    "error": "unknown_capability",
                    "detail": f"没有注册能力 {capability!r}"}
        if action not in role["actions"]:
            return {"ok": False, "capability": capability, "action": action,
                    "error": "unknown_action",
                    "detail": f"能力 {capability} 没有动作 {action!r}"}
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"ok": False, "capability": capability, "action": action,
                    "error": "bad_params", "detail": "params 必须是 JSON 对象"}
        defn = self._cap_def[capability]
        task: Dict[str, Any] = {"capability": capability, "action": action,
                                "params": params}
        if isinstance(instruction, str) and instruction.strip():
            task["instruction"] = instruction.strip()
        if isinstance(ctx, Mapping):
            keep = {k: ctx[k] for k in ("agent_id", "task_id") if k in ctx}
            if keep:
                task["context"] = keep
        try:
            prompt = self._build_task_prompt(defn, task)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "capability": capability, "action": action,
                    "subagent": defn.name, "error": "bad_params", "detail": str(exc)}
        if len(prompt) > self.max_prompt_chars:
            return {"ok": False, "capability": capability, "action": action,
                    "subagent": defn.name, "error": "prompt_too_large",
                    "detail": f"{len(prompt)} > {self.max_prompt_chars}"}
        t0 = time.time()
        try:
            raw = self.runner.run(agent=defn.name, prompt=prompt, definition=defn)
        except Exception as exc:  # noqa: BLE001 - 单个子代理异常不能拖垮整批
            return {"ok": False, "capability": capability, "action": action,
                    "subagent": defn.name, "error": "runner_error",
                    "detail": f"{type(exc).__name__}: {exc}"}
        if not isinstance(raw, Mapping):
            return {"ok": False, "capability": capability, "action": action,
                    "subagent": defn.name, "error": "bad_runner_result",
                    "detail": f"runner 返回 {type(raw).__name__}，期望 dict"}
        out = dict(raw)
        out.setdefault("subagent", defn.name)
        out["capability"] = capability
        out["action"] = action
        out.setdefault("duration_ms", int((time.time() - t0) * 1000))
        ok = bool(out.get("ok"))
        output = out.get("output")
        if ok and isinstance(output, Mapping) and output.get("ok") is False:
            out["ok"] = False
            if not out.get("error"):
                out["error"] = output.get("error") or "subagent_reported_failure"
        else:
            out["ok"] = ok
        return out

    def _direct_handler(self, capability: str, action: str):
        def _handler(params: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
            res = self._invoke(capability, action, params, ctx)
            if res.get("ok") and "output" in res:
                return res["output"]
            return {
                "ok": False,
                "error": res.get("error") or "subagent_failed",
                "detail": res.get("detail") or res.get("output"),
                "subagent": res.get("subagent"),
                "capability": capability,
                "action": action,
            }
        return _handler

    def _delegate_one(self, index: int, task: Any,
                      ctx: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(task, Mapping):
            return {"index": index, "ok": False, "error": "invalid_task",
                    "detail": "tasks 的每一项必须是对象"}
        cap = task.get("capability") or task.get("role")
        action = task.get("action")
        if not isinstance(cap, str) or not cap.strip():
            return {"index": index, "ok": False, "error": "missing_capability"}
        if not isinstance(action, str) or not action.strip():
            return {"index": index, "ok": False, "capability": cap,
                    "error": "missing_action"}
        cap, action = cap.strip(), action.strip()
        if cap not in self.lead_capabilities:
            return {"index": index, "capability": cap, "action": action,
                    "ok": False, "error": "capability_not_allowed",
                    "detail": f"lead {self.lead_name} 未绑定能力 {cap!r}"}
        res = self._invoke(cap, action, task.get("params"), ctx,
                           instruction=task.get("instruction"))
        res["index"] = index
        return res

    def delegate(self, params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
                 ) -> Dict[str, Any]:
        """一个 lead 角色把一批任务分给不同能力的 Claude subagent 并发执行。"""
        if not self.lead_name:
            return {"ok": False, "error": "no_lead_role"}
        if not isinstance(params, dict):
            return {"ok": False, "error": "bad_params",
                    "detail": "params 必须是 JSON 对象", "results": []}
        raw_tasks = params.get("tasks")
        if raw_tasks is None and "calls" in params:
            raw_tasks = params.get("calls")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return {"ok": False, "error": "empty_tasks", "lead": self.lead_name,
                    "detail": "需要非空 tasks 列表", "results": []}
        if len(raw_tasks) > self.max_tasks:
            return {"ok": False, "error": "too_many_tasks", "lead": self.lead_name,
                    "detail": f"{len(raw_tasks)} > {self.max_tasks}",
                    "max_tasks": self.max_tasks, "results": []}
        requested = params.get("max_workers")
        workers = self.max_workers
        if requested is not None:
            if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
                return {"ok": False, "error": "bad_max_workers", "lead": self.lead_name,
                        "detail": "max_workers 必须是正整数", "results": []}
            workers = min(requested, self.max_workers)
        workers = max(1, min(workers, len(raw_tasks)))
        results: List[Dict[str, Any]] = [{} for _ in raw_tasks]
        if workers == 1:
            for i, task in enumerate(raw_tasks):
                results[i] = self._delegate_one(i, task, ctx)
        else:
            with ThreadPoolExecutor(max_workers=workers,
                                    thread_name_prefix="claude-subagent") as pool:
                futures = [pool.submit(self._delegate_one, i, task, ctx)
                           for i, task in enumerate(raw_tasks)]
                for i, fut in enumerate(futures):
                    try:
                        results[i] = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        results[i] = {"index": i, "ok": False, "error": "worker_error",
                                      "detail": f"{type(exc).__name__}: {exc}"}
        failed = [r.get("index") for r in results if not r.get("ok")]
        return {
            "ok": bool(results) and not failed,
            "lead": self.lead_name,
            "count": len(results),
            "succeeded": len(results) - len(failed),
            "failed": len(failed),
            "failed_indexes": failed,
            "max_workers": workers,
            "subagents": sorted({str(r.get("subagent")) for r in results
                                 if r.get("subagent")}),
            "results": results,
        }

    def handlers(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for role in self.roles:
            out[role["name"]] = {
                action: self._direct_handler(role["name"], action)
                for action in role["actions"]
            }
        if self.lead_name:
            out[self.lead_name] = {"delegate": self.delegate}
        return out

    def register(self, runtime: Any) -> Any:
        """把子能力 handler 与 lead/delegate 挂到 AgentRuntime（或同接口对象）。"""
        for cap, actions in self.handlers().items():
            for action, fn in actions.items():
                runtime.add_handler(cap, action, fn)
        return runtime


def _parse_cli_tools(raw: Optional[str]) -> Any:
    if not raw:
        return None
    return raw


def build_definitions_cli(*, preset: Optional[str] = None, project: Optional[str] = None,
                          capabilities: Optional[Sequence[str]] = None,
                          tools: Any = None, model: Optional[str] = None
                          ) -> List[SubagentDefinition]:
    if bool(preset) == bool(project):
        raise ValueError("--preset 与 --project 必须且只能给一个")
    if preset:
        if preset != "code-review":
            raise ValueError(f"不支持的 preset：{preset!r}（当前只有 code-review）")
        defs = code_review_definitions(tools=tools if tools is not None
                                       else CODE_REVIEW_TOOLS, model=model)
    else:
        from ..projects import REGISTRY
        try:
            proj = REGISTRY.get(str(project))
        except KeyError:
            raise ValueError(f"未知项目：{project!r}") from None
        roles = proj.role_specs()
        if capabilities:
            wanted = set(capabilities)
            roles = [r for r in roles if r.name in wanted]
            missing = wanted - {r.name for r in roles}
            if missing:
                raise ValueError(f"项目 {project} 没有能力：{sorted(missing)}")
        defs = definitions_from_roles(roles, tools=tools, model=model)
    if capabilities:
        wanted = set(capabilities)
        filtered = [d for d in defs if wanted & set(d.capabilities)]
        missing = wanted - {c for d in filtered for c in d.capabilities}
        if missing:
            raise ValueError(f"所选定义里没有能力：{sorted(missing)}")
        defs = filtered
    return defs


def _read_params_param(params: Optional[str], params_file: Optional[str]
                       ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if params_file:
        if params_file == "-":
            raw = sys.stdin.read()
        else:
            try:
                raw = Path(params_file).read_text(encoding="utf-8")
            except OSError as exc:
                return None, f"读取 params 文件失败：{exc}"
    else:
        raw = params or "{}"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"params 不是合法 JSON：{exc}"
    if not isinstance(data, dict):
        return None, "params 顶层必须是 JSON 对象"
    return data, None


def _main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m multi_agent.integrations.claude_subagents",
        description="Claude Code subagent 适配：安装定义 / 子代理侧执行确定性能力")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("install", help="生成 .claude/agents/*.md 定义")
    p.add_argument("--preset", default=None, choices=["code-review"])
    p.add_argument("--project", default=None)
    p.add_argument("--capability", action="append", default=None)
    p.add_argument("--out", default=".claude/agents")
    p.add_argument("--tools", default=None, help="逗号分隔的工具名")
    p.add_argument("--model", default=None)
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--print", dest="print_only", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("exec", help="在子代理里执行本地确定性能力")
    p.add_argument("--capability", required=True)
    p.add_argument("--action", required=True)
    p.add_argument("--params", default="{}")
    p.add_argument("--params-file", default=None)
    p.add_argument("--json", action="store_true")

    args = ap.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "exec":
        params, err = _read_params_param(args.params, args.params_file)
        if err:
            print(json.dumps({"ok": False, "error": "bad_params", "detail": err},
                             ensure_ascii=False))
            return 2
        out = local_action(args.capability, args.action, params)
        print(json.dumps(out, ensure_ascii=False, indent=2 if args.json else None))
        return 0

    try:
        defs = build_definitions_cli(
            preset=args.preset, project=args.project,
            capabilities=args.capability, tools=_parse_cli_tools(args.tools),
            model=args.model)
    except ValueError as exc:
        print(f"生成定义失败：{exc}", file=sys.stderr)
        return 2
    if args.print_only:
        print(json.dumps([d.to_dict() for d in defs], ensure_ascii=False, indent=2))
        return 0
    try:
        res = write_agent_files(defs, args.out, overwrite=args.overwrite)
    except (FileExistsError, ValueError) as exc:
        print(f"写入定义失败：{exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({**res, "definitions": [d.to_dict() for d in defs]},
                         ensure_ascii=False, indent=2))
    else:
        print(f"Claude subagent 定义：写入 {len(res['written'])} 个，"
              f"未变 {len(res['unchanged'])} 个 → {res['dir']}")
        for item in defs:
            print(f"  {item.name:<16} ← {','.join(item.capabilities)}  "
                  f"({', '.join(item.actions)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
