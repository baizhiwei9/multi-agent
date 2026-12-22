"""外部命令绑定器：把任意本地命令（如 Claude Code 的 ``claude -p``）接成 Hub 上的 Agent。

为什么是「出站绑定器」而不是「向 Hub 发一个绑定器文件」
--------------------------------------------------------
Hub 的 Agent 协议本来就是出站的：``register → heartbeat → 长轮询 inbox → result``，
Agent 不需要公网入口，也不需要往 Hub 推任何东西。所以在 Claude Code 所在机器上
起一条 ``multi-agent attach ... --command "claude -p --output-format json"`` 就行：

- 它按声明的角色/动作注册到 Hub（带模型、槽位、标签）；
- 领到任务后把任务说明（或整份 JSON）写到命令 stdin；
- 读命令 stdout，按 JSON/纯文本整理成任务结果回传 Hub。

不经过 shell（命令用 shlex 拆成 argv 列表），超时/非零退出码/命令缺失都会变成明确的
handler_error，而不是静默卡住。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Union

from .client import AgentRuntime

#: Claude Code 无交互调用的默认命令；prompt 走 stdin，输出 JSON。
DEFAULT_CLAUDE_COMMAND = "claude -p --output-format json"

#: 常见 Agent CLI 的接入预设。命令只是方便复制的默认值，可在面板里改成自定义命令；
#: 含 ``{prompt}`` 的地方会把任务说明替换进参数（否则任务走 stdin）。
#: - claude: Claude Code headless，stdin → stdout JSON（result 字段展开为 text）
#: - codex: Codex CLI exec，stdin → JSONL 事件流
#: - openclaw: OpenClaw（龙虾）agent --message
#: - hermes: Hermes agent chat -q
#: - dsh: DeepSeek Harness，不走文本命令，直接走本仓 DSH SDK 适配（dsh --profile sdk）
#: - custom: 其他项目/自研 Agent，可任意填命令（stdin 或 {prompt}）
ATTACH_PRESETS: Dict[str, Dict[str, Any]] = {
    "claude": {
        "label": "Claude Code",
        "command": DEFAULT_CLAUDE_COMMAND,
        "output_format": "json",
        "note": "prompt 走 stdin，stdout 解析 JSON；result 展开为 text",
    },
    "codex": {
        "label": "Codex",
        "command": "codex exec --json -",
        "output_format": "jsonl",
        "note": "prompt 走 stdin，stdout 解析 JSONL 事件流取最后一条 agent_message",
    },
    "openclaw": {
        "label": "OpenClaw / 龙虾",
        "command": "openclaw agent --message {prompt} --json",
        "output_format": "json",
        "note": "prompt 作为 --message 参数传入",
    },
    "hermes": {
        "label": "Hermes",
        "command": "hermes chat -q {prompt}",
        "output_format": "text",
        "note": "prompt 作为 -q 参数传入，输出按文本返回",
    },
    "dsh": {
        "label": "DSH / DeepSeek Harness",
        "command": "dsh --profile sdk",
        "output_format": "json",
        "backend": "dsh",
        "note": "直接走 DSH SDK stdio 会话（dsh --profile sdk），不经过文本命令",
    },
    "custom": {
        "label": "自定义命令",
        "command": "",
        "output_format": "json",
        "note": "自己填命令；默认 stdin 传任务，命令里写 {prompt} 则作为参数传入",
    },
}

#: 常见别名（大小写不敏感）
ATTACH_PRESET_ALIASES: Dict[str, str] = {
    "claude-code": "claude",
    "claude_code": "claude",
    "claudecode": "claude",
    "codex-cli": "codex",
    "lobster": "openclaw",
    "龙虾": "openclaw",
    "open-claw": "openclaw",
    "deepseek-harness": "dsh",
    "deepseek_harness": "dsh",
    "dsh-subagents": "dsh",
    "generic": "custom",
}


def resolve_attach_preset(name: Any) -> tuple:
    """把预设名/别名解析成 ``(canonical_id, preset_dict)``；未知抛 ValueError。"""
    key = str(name or "").strip().lower()
    key = ATTACH_PRESET_ALIASES.get(key, key)
    if key not in ATTACH_PRESETS:
        raise ValueError(
            f"未知接入预设 {name!r}；可选：{', '.join(ATTACH_PRESETS)}")
    return key, dict(ATTACH_PRESETS[key])


def _parse_jsonl_output(stdout: str) -> Any:
    """解析 JSONL 事件流（Codex 等）；优先取最后一条 agent_message / result。"""
    events: List[Any] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    if not events:
        return {"text": stdout.strip()}
    last_text = ""
    last_payload: Any = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        # Codex: {"type":"item.completed","item":{"type":"agent_message","text":"..."}}
        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") in (
                "agent_message", "assistant_message", "message"):
            if isinstance(item.get("text"), str) and item["text"].strip():
                last_text = item["text"]
        # 通用：{"type":"message"/"result", "result"/"text": "..."}
        for key in ("result", "text", "response"):
            val = ev.get(key)
            if isinstance(val, str) and val.strip() and ev.get("type") in (
                    "result", "message", "assistant", "final", "response"):
                last_text = val
                last_payload = val
        if ev.get("type") == "result" and ev.get("result") is not None:
            last_payload = ev.get("result")
    if isinstance(last_payload, dict):
        if isinstance(last_payload.get("result"), str):
            return {"text": last_payload["result"], "raw": last_payload}
        return last_payload
    if last_text:
        return {"text": last_text, "raw": {"event_count": len(events),
                                           "last": events[-1]}}
    return {"text": stdout.strip(), "raw": {"event_count": len(events),
                                            "last": events[-1]}}


def parse_command_output(stdout: str, *, parse_json: bool = True,
                         output_format: str = "json") -> Any:
    """整理命令 stdout：JSON / JSONL / 纯文本；Claude CLI 的 ``result`` 展开为 ``text``。"""
    text = str(stdout or "").strip()
    if not text:
        return {"text": ""}
    fmt = str(output_format or "json").lower()
    if fmt == "text" or not parse_json:
        return {"text": text}
    if fmt == "jsonl":
        return _parse_jsonl_output(text)
    if fmt == "auto":
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if len(lines) > 1:
            try:
                json.loads(text)
            except ValueError:
                parsed = _parse_jsonl_output(text)
                if parsed.get("text") != text or parsed.get("raw"):
                    return parsed
    data: Any = None
    try:
        data = json.loads(text)
    except ValueError:
        # 兼容 ```json 围栏
        if "```" in text:
            chunk = text.split("```", 2)
            if len(chunk) == 3:
                body = chunk[1].strip()
                if body.lower().startswith("json"):
                    body = body[4:].strip()
                try:
                    data = json.loads(body)
                except ValueError:
                    data = None
    if isinstance(data, dict):
        if "result" in data:
            result = data["result"]
            if isinstance(result, str):
                return {"text": result, "raw": data}
            return {"result": result, "raw": data}
        return data
    if isinstance(data, list):
        return {"items": data}
    return {"text": text}


def build_task_input(capability: str, action: str, params: Dict[str, Any],
                     *, task_id: str = "", agent_id: str = "",
                     prompt_mode: str = "prompt") -> str:
    body = {"capability": capability, "action": action,
            "task_id": task_id, "agent_id": agent_id, "params": params}
    if prompt_mode == "json":
        return json.dumps(body, ensure_ascii=False)
    return (
        "你收到一个 multi-agent Hub 任务。\n"
        f"capability: {capability}\n"
        f"action: {action}\n"
        f"task_id: {task_id or '-'}\n\n"
        "params (JSON):\n"
        f"{json.dumps(params, ensure_ascii=False, indent=2)}\n\n"
        "请直接完成任务，并用文字或 JSON 给出结果。"
    )


class CommandAgent:
    """把一个本地命令包成 Hub 上的 Agent（可绑多个角色/动作）。

    每个声明的 ``(role, action)`` 都挂同一个命令 handler；任务参数通过 stdin 传入，
    结果取 stdout。``parse_json=True`` 时 JSON 输出原样作为结果，Claude Code
    ``--output-format json`` 的 ``{"result": "..."}`` 会整理成 ``{"text": ...,
    "raw": ...}``。
    """

    def __init__(self, hub_url: str, agent_id: str,
                 roles: Sequence[Dict[str, Any]],
                 command: Union[str, Sequence[str]],
                 token: Optional[str] = None,
                 concurrency: int = 1,
                 slots: Optional[int] = None,
                 poll_wait: float = 20,
                 ttl_s: float = 60,
                 model: str = "", model_kind: str = "",
                 models: Optional[Sequence[str]] = None,
                 labels: Optional[Dict[str, Any]] = None,
                 meta: Optional[Dict[str, Any]] = None,
                 cwd: Optional[str] = None,
                 env: Optional[Dict[str, str]] = None,
                 timeout_s: float = 600.0,
                 prompt_mode: str = "prompt",
                 parse_json: bool = True,
                 output_format: str = "json"):
        if isinstance(command, str):
            argv = shlex.split(command)
        else:
            argv = [str(x) for x in command]
        if not argv:
            raise ValueError("command 不能为空")
        if prompt_mode not in ("prompt", "json"):
            raise ValueError("prompt_mode 只能是 prompt / json")
        self.command: List[str] = argv
        self.cwd = cwd
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.timeout_s = max(0.1, float(timeout_s))
        self.prompt_mode = prompt_mode
        self.output_format = str(output_format or "json").lower()
        if self.output_format not in ("json", "jsonl", "text", "auto"):
            raise ValueError("output_format 只能是 json / jsonl / text / auto")
        self.parse_json = bool(parse_json) and self.output_format != "text"
        self.runtime = AgentRuntime(
            hub_url, agent_id, list(roles), token=token,
            concurrency=concurrency, poll_wait=poll_wait, ttl_s=ttl_s,
            labels=labels, model=model, model_kind=model_kind,
            models=list(models or []), slots=slots, meta=meta)
        for role in self.runtime.roles:
            for action in role["actions"]:
                self.runtime.add_handler(
                    role["name"], action,
                    self._make_handler(role["name"], action))

    @property
    def agent_id(self) -> str:
        return self.runtime.agent_id

    def _make_handler(self, capability: str, action: str):
        def handler(params: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
            return self.run_command(capability, action, params, ctx or {})
        return handler

    def run_command(self, capability: str, action: str,
                    params: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
        text = build_task_input(
            capability, action, params,
            task_id=str(ctx.get("task_id") or ""),
            agent_id=str(ctx.get("agent_id") or self.agent_id),
            prompt_mode=self.prompt_mode)
        env = os.environ.copy()
        env.update(self.env)
        env["MULTI_AGENT_TASK_ID"] = str(ctx.get("task_id") or "")
        env["MULTI_AGENT_CAPABILITY"] = capability
        env["MULTI_AGENT_ACTION"] = action
        started = time.time()
        prompt_in_argv = any("{prompt}" in tok for tok in self.command)
        argv = ([tok.replace("{prompt}", text) for tok in self.command]
                if prompt_in_argv else list(self.command))
        try:
            proc = subprocess.run(
                argv, input=(None if prompt_in_argv else text),
                capture_output=True, text=True,
                timeout=self.timeout_s, cwd=self.cwd, env=env)
        except FileNotFoundError:
            raise RuntimeError(f"外部命令不存在：{argv[0]!r}") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"外部命令超时（{self.timeout_s}s）：{' '.join(self.command)}") from None
        except OSError as e:
            raise RuntimeError(f"外部命令启动失败：{type(e).__name__}: {e}") from None
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise RuntimeError(
                f"外部命令退出码 {proc.returncode}：{tail}")
        result = parse_command_output(
            proc.stdout, parse_json=self.parse_json,
            output_format=self.output_format)
        if isinstance(result, dict):
            result.setdefault("duration_ms", int((time.time() - started) * 1000))
        return result

    def start(self) -> Dict[str, Any]:
        return self.runtime.start()

    def stop(self) -> None:
        self.runtime.stop()


class DSHCommandAgent(CommandAgent):
    """把 DSH（DeepSeek Harness）SDK 会话包成 Hub Agent。

    复用 ``CommandAgent`` 的注册/心跳/并发/结果整理，只把执行器换成
    ``DSHSubagentRunner``：每个任务启动独立 ``dsh --profile sdk`` 会话，
    不经过 shell / stdin 命令；失败明确抛成 handler_error。
    """

    def __init__(self, hub_url: str, agent_id: str,
                 roles: Sequence[Dict[str, Any]],
                 *, token: Optional[str] = None,
                 concurrency: int = 1, slots: Optional[int] = None,
                 poll_wait: float = 20, ttl_s: float = 60,
                 model: str = "", model_kind: str = "",
                 models: Optional[Sequence[str]] = None,
                 labels: Optional[Dict[str, Any]] = None,
                 meta: Optional[Dict[str, Any]] = None,
                 cwd: Optional[str] = None,
                 env: Optional[Dict[str, str]] = None,
                 timeout_s: float = 600.0,
                 prompt_mode: str = "prompt",
                 dsh_command: Any = "dsh", profile: str = "sdk",
                 provider: str = "deepseek-official",
                 dsh_model: str = "", permission_mode: Optional[str] = None,
                 runner: Any = None):
        self.dsh_runner = runner
        if self.dsh_runner is None:
            from .integrations.dsh_subagents import DSHSubagentRunner
            self.dsh_runner = DSHSubagentRunner(
                command=dsh_command, profile=profile, cwd=cwd,
                provider=provider or "deepseek-official",
                model=dsh_model or "deepseek-flash",
                permission_mode=permission_mode,
                timeout_s=max(0.1, float(timeout_s)), env=env,
                strict_json=False)
        super().__init__(
            hub_url, agent_id, roles, [str(dsh_command) or "dsh"],
            token=token, concurrency=concurrency, slots=slots,
            poll_wait=poll_wait, ttl_s=ttl_s, model=model,
            model_kind=model_kind, models=models, labels=labels, meta=meta,
            cwd=cwd, env=env, timeout_s=timeout_s, prompt_mode=prompt_mode,
            parse_json=False, output_format="text")

    def run_command(self, capability: str, action: str,
                    params: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
        prompt = build_task_input(
            capability, action, params,
            task_id=str(ctx.get("task_id") or ""),
            agent_id=str(ctx.get("agent_id") or self.agent_id),
            prompt_mode=self.prompt_mode)
        started = time.time()
        res = self.dsh_runner.run(self.agent_id, prompt, strict_json=False)
        if not isinstance(res, dict):
            raise RuntimeError(f"DSH 返回格式错误：{type(res).__name__}")
        if not res.get("ok"):
            detail = res.get("detail")
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False) if detail else ""
            raise RuntimeError(
                f"DSH 执行失败（{res.get('error') or 'unknown'}）：{detail}".strip())
        output = res.get("output")
        if isinstance(output, dict):
            result: Dict[str, Any] = {
                "text": json.dumps(output, ensure_ascii=False),
                "data": output,
                "session_id": res.get("session_id") or "",
                "subagent": res.get("subagent") or self.agent_id,
            }
        elif isinstance(output, str):
            result = {"text": output, "session_id": res.get("session_id") or "",
                      "subagent": res.get("subagent") or self.agent_id}
        else:
            result = {"result": output, "session_id": res.get("session_id") or "",
                      "subagent": res.get("subagent") or self.agent_id}
        result["duration_ms"] = int((time.time() - started) * 1000)
        return result
