"""DeepSeek Harness subagent 适配：把 multi-agent 角色/能力绑定到 DSH 子代理。

和 ``claude_subagents`` 对齐，但执行器换成 DSH 自己的 SDK stdio 协议：

1. ``DSHSubagentRunner`` 启动一个 ``dsh --profile sdk`` 进程，通过 NDJSON
   JSON-RPC 初始化、创建一个子会话、提交任务、等待完成并收集最终回答；
2. ``DSHSubagentBridge`` 复用 ``SubagentBridge`` 的 lead 角色扇出、任务校验、
   结果保序与失败汇总；
3. 每个任务对应一个独立的 DSH 会话/进程，不同 capability 走不同角色 prompt。

边界：子进程使用宿主自己的 DSH profile 与凭据；不绕过 DSH 的权限策略，不把
凭据写进命令行或日志。默认严格解析最终回答为 JSON（可 ``strict_json=False``
放宽），失败会明确返回 ``ok=False``，不捏造结果。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .claude_subagents import (
    CODE_REVIEW_TOOLS,
    SubagentBridge,
    SubagentDefinition,
    _normalize_roles,
    _parse_result_payload,
    _read_params_param,
    _tail,
    definitions_from_roles as _claude_definitions_from_roles,
    local_action as _claude_local_action,
)


class _RpcError(RuntimeError):
    def __init__(self, message: str, code: Any = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class _SdkProcess:
    """最小 DSH SDK NDJSON JSON-RPC 客户端（一进程多请求，单线程写/读）。"""

    def __init__(self, command: Sequence[str], *, cwd: Optional[str],
                 env: Mapping[str, str]):
        self.proc = subprocess.Popen(
            list(command), cwd=cwd, env=dict(env),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        self._next_id = 0
        self._pending: Dict[int, Dict[str, Any]] = {}
        self._notifications: List[Dict[str, Any]] = []
        self._stderr: List[str] = []
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = False
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._stderr_reader.start()

    # ------------------------------------------------------------ I/O
    def _write(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self.proc.stdin is None:
                raise _RpcError("DSH 进程 stdin 已关闭")
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _read_stderr(self) -> None:
        try:
            for line in self.proc.stderr or ():
                with self._lock:
                    self._stderr.append(line)
        except (OSError, ValueError):
            pass

    def _read_stdout(self) -> None:
        eof = False
        try:
            for line in self.proc.stdout or ():
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and "method" not in message:
                    with self._lock:
                        waiter = self._pending.pop(message.get("id"), None)
                    if waiter is not None:
                        waiter["message"] = message
                        waiter["event"].set()
                elif "method" in message:
                    if "id" in message:
                        self._answer_server_request(message)
                    else:
                        with self._lock:
                            self._notifications.append(message)
        finally:
            eof = True
            with self._lock:
                waiters = list(self._pending.values())
                self._pending.clear()
            for waiter in waiters:
                waiter["eof"] = True
                waiter["event"].set()

    def _answer_server_request(self, message: Mapping[str, Any]) -> None:
        """无人值守调用默认拒绝审批/提问，避免子会话永久挂起。"""
        method = str(message.get("method") or "")
        request_id = message.get("id")
        try:
            if method == "approval/request":
                result: Any = {"outcome": "cancelled"}
            elif method == "user-question/ask":
                result = {"cancelled": True}
            else:
                self._write({"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": -32601, "message": f"unsupported {method}"}})
                return
            self._write({"jsonrpc": "2.0", "id": request_id, "result": result})
        except (OSError, ValueError, _RpcError):
            pass

    # ------------------------------------------------------------ requests
    def request(self, method: str, params: Any, timeout: float) -> Any:
        if self._closed:
            raise _RpcError("DSH 进程已关闭")
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            waiter = {"event": threading.Event(), "message": None, "eof": False}
            self._pending[request_id] = waiter
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method,
                     "params": params})
        if not waiter["event"].wait(max(0.1, timeout)):
            with self._lock:
                self._pending.pop(request_id, None)
            raise TimeoutError(f"{method} 超时（{timeout}s）")
        message = waiter.get("message")
        if message is None:
            raise _RpcError(f"DSH 进程在 {method} 完成前退出")
        if message.get("error"):
            error = message.get("error") or {}
            if not isinstance(error, dict):
                error = {"message": str(error)}
            raise _RpcError(str(error.get("message") or "DSH 返回错误"),
                            code=error.get("code"), data=error.get("data"))
        return message.get("result")

    @property
    def notifications(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._notifications)

    def stderr_tail(self, limit: int = 2000) -> str:
        with self._lock:
            return _tail("".join(self._stderr), limit)

    def close(self, timeout: float = 5.0) -> int:
        if self._closed:
            return self.proc.returncode if self.proc.returncode is not None else -1
        try:
            if self.proc.poll() is None:
                try:
                    self.request("shutdown", {}, min(timeout, 2.0))
                except (TimeoutError, _RpcError, OSError, ValueError):
                    if self.proc.poll() is None:
                        self.proc.terminate()
            if self.proc.stdin is not None:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
            if self.proc.poll() is None:
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=2.0)
            return self.proc.returncode if self.proc.returncode is not None else -1
        finally:
            self._closed = True


def _assistant_result(events: Iterable[Mapping[str, Any]],
                      session_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """从 session.event 通知里取最后一条非空 assistant 文本和最后一个 turn 结果。"""
    last_text = ""
    reason: Optional[Dict[str, Any]] = None
    for message in events:
        if message.get("method") != "session.event":
            continue
        params = message.get("params") or {}
        if params.get("sessionId") != session_id:
            continue
        event = params.get("event") or {}
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        data = event.get("data") or {}
        if kind == "assistant/message":
            payload = data.get("message") or {}
            content = payload.get("content") or []
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            joined = "".join(parts)
            if joined.strip():
                last_text = joined
        elif kind == "turn/end":
            raw = data.get("reason")
            if isinstance(raw, dict):
                reason = raw
    return last_text, reason


def _content_text(content: Any) -> str:
    """把 assistant content blocks 里的文本拼起来；图片等其它块忽略。"""
    if isinstance(content, str):
        return content
    parts: List[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
    return "".join(parts)


def _subagent_events(events: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """从本轮 SDK 通知里提取 DSH 原生 subagent 的 started/finished 事件。

    SDK 只对进程内的 local subagent 发这两个通知；``parentSessionId`` 可能是
    supervisor 根会话，也可能是另一个子 Agent（嵌套）。保留完整父子关系，
    调用方可以据此画 DAG。
    """
    started: List[Dict[str, Any]] = []
    finished: List[Dict[str, Any]] = []
    for message in events:
        method = message.get("method")
        if method not in ("subagent.started", "subagent.finished"):
            continue
        params = message.get("params") or {}
        if not isinstance(params, dict):
            continue
        if method == "subagent.started":
            started.append({
                "parentSessionId": str(params.get("parentSessionId") or ""),
                "childSessionId": str(params.get("childSessionId") or ""),
            })
        else:
            summary = _content_text(params.get("lastAssistantMessage") or [])
            finished.append({
                "provider": str(params.get("provider") or ""),
                "agentId": str(params.get("agentId") or ""),
                "parentSessionId": str(params.get("parentSessionId") or ""),
                "childSessionId": str(params.get("childSessionId") or ""),
                "status": str(params.get("status") or ""),
                "stopReason": params.get("stopReason"),
                "summary": _tail(summary, 1000),
            })
    return {"started": started, "finished": finished}


class DSHChatSession:
    """一个可多轮续聊的 DSH SDK 会话（同一进程/同一 sessionId）。

    与 ``DSHSubagentRunner`` 的区别：runner 每个任务起一个独立进程、一轮就关；
    这里保留 DSH 进程和会话，把评审/测试发现通过下一轮 ``session/prompt``
    发回**同一个 harness 会话**继续修，直到通过或达到轮次上限。

    典型用法::

        session = DSHChatSession(cwd=repo, permission_mode="workspace-write").start()
        try:
            first = session.prompt("实现需求……")
            second = session.prompt("评审发现问题，请继续修：" + findings)
        finally:
            session.close()

    边界与 runner 相同：不绕过 DSH 权限策略，不复制/打印凭据，失败明确返回
    ``ok=False``；子会话的审批请求在无人值守时按取消处理，不会伪装成成功。
    """

    def __init__(self, *, command: Any = "dsh", profile: Optional[str] = "sdk",
                 cwd: Any = None, provider: str = "deepseek-official",
                 model: str = "deepseek-flash",
                 reasoning_effort: Optional[str] = None,
                 max_tokens: Optional[int] = None,
                 permission_mode: Optional[str] = None,
                 timeout_s: float = 600.0, env: Optional[Mapping[str, str]] = None,
                 dsh_home: Any = None, session_id: Optional[str] = None):
        if isinstance(command, str):
            self.command = shlex.split(command)
        else:
            self.command = [str(x) for x in command]
        if not self.command:
            raise ValueError("dsh 命令不能为空")
        self.profile = profile
        self.cwd = str(cwd) if cwd is not None else None
        if self.cwd and not Path(self.cwd).is_dir():
            raise ValueError(f"cwd 不存在或不是目录：{self.cwd}")
        self.provider = str(provider)
        self.model = str(model)
        self.reasoning_effort = reasoning_effort
        self.max_tokens = max_tokens
        self.permission_mode = permission_mode
        self.timeout_s = max(0.1, float(timeout_s))
        self.env = dict(env or {})
        self.dsh_home = str(dsh_home) if dsh_home is not None else None
        self.session_id = session_id or f"session-{uuid.uuid4()}"
        self._process: Optional[_SdkProcess] = None
        self._closed = False
        self._turns = 0

    @property
    def started(self) -> bool:
        return self._process is not None and not self._closed

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in self.env.items()})
        if self.dsh_home:
            env["DSH_HOME"] = self.dsh_home
        if self.permission_mode:
            env["DSH_PERMISSION_MODE"] = str(self.permission_mode)
        else:
            env.pop("DSH_PERMISSION_MODE", None)
        return env

    def _command(self) -> List[str]:
        cmd = [*self.command]
        if self.profile:
            cmd.extend(["--profile", str(self.profile)])
        return cmd

    def start(self) -> "DSHChatSession":
        """启动 SDK 进程并完成 initialize；返回自身便于链式调用。"""
        if self._closed:
            raise RuntimeError("DSH 会话已关闭")
        if self._process is not None:
            return self
        try:
            self._process = _SdkProcess(self._command(), cwd=self.cwd, env=self._env())
        except FileNotFoundError as exc:
            raise RuntimeError(f"dsh 命令不存在：{exc}") from exc
        except OSError as exc:
            raise RuntimeError(f"启动 DSH 失败：{type(exc).__name__}: {exc}") from exc
        initialize: Dict[str, Any] = {
            "cwd": str(Path(self.cwd).resolve()) if self.cwd else os.getcwd(),
            "provider": self.provider,
            "model": self.model,
        }
        if self.reasoning_effort:
            initialize["reasoningEffort"] = self.reasoning_effort
        if self.max_tokens is not None:
            initialize["maxTokens"] = int(self.max_tokens)
        try:
            self._process.request("initialize", initialize, self.timeout_s)
        except Exception:
            self.close()
            raise
        return self

    def prompt(self, text: str, *, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        """在同一个会话里提交一轮输入并等待该轮结束。

        返回 ``{ok, text, error?, reason?, session_id, turn, duration_ms}``；
        不会因为模型/工具失败而抛异常，失败原因显式写入返回值。
        """
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "empty_prompt", "text": "",
                    "session_id": self.session_id, "turn": self._turns,
                    "subagents": {"started": [], "finished": []}}
        if self._closed:
            return {"ok": False, "error": "closed", "text": "",
                    "session_id": self.session_id, "turn": self._turns,
                    "subagents": {"started": [], "finished": []}}
        if self._process is None:
            try:
                self.start()
            except Exception as exc:  # noqa: BLE001 - 启动失败要能显示给页面
                return {"ok": False, "error": "dsh_not_started", "detail": str(exc),
                        "text": "", "session_id": self.session_id, "turn": self._turns,
                        "subagents": {"started": [], "finished": []}}
        timeout = self.timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        self._turns += 1
        started = time.time()
        before = len(self._process.notifications)
        try:
            self._process.request("session/prompt", {
                "sessionId": self.session_id,
                "contentBlocks": [{"type": "text", "text": text}],
            }, timeout)
            self._process.request("session/wait", {"sessionId": self.session_id}, timeout)
        except TimeoutError:
            return {"ok": False, "error": "timeout", "text": "",
                    "detail": f"超过 {timeout}s", "session_id": self.session_id,
                    "turn": self._turns,
                    "subagents": {"started": [], "finished": []},
                    "duration_ms": int((time.time() - started) * 1000)}
        except _RpcError as exc:
            return {"ok": False, "error": "dsh_error", "text": "",
                    "detail": str(exc), "session_id": self.session_id,
                    "turn": self._turns,
                    "subagents": {"started": [], "finished": []},
                    "duration_ms": int((time.time() - started) * 1000)}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": "dsh_error", "text": "",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "session_id": self.session_id, "turn": self._turns,
                    "subagents": {"started": [], "finished": []},
                    "duration_ms": int((time.time() - started) * 1000)}
        events = self._process.notifications[before:]
        text_out, reason = _assistant_result(events, self.session_id)
        subagents = _subagent_events(events)
        duration = int((time.time() - started) * 1000)
        if reason is not None and reason.get("kind") != "completed":
            return {"ok": False, "error": "turn_failed", "text": text_out,
                    "detail": reason, "session_id": self.session_id,
                    "turn": self._turns, "duration_ms": duration,
                    "subagents": subagents}
        if not text_out.strip():
            return {"ok": False, "error": "empty_output", "text": "",
                    "detail": "本轮结束但没有 assistant 文本",
                    "session_id": self.session_id, "turn": self._turns,
                    "duration_ms": duration, "subagents": subagents}
        return {"ok": True, "text": text_out, "session_id": self.session_id,
                "turn": self._turns, "duration_ms": duration,
                "subagents": subagents}

    def close(self, timeout: float = 5.0) -> int:
        if self._closed:
            return -1
        self._closed = True
        process, self._process = self._process, None
        if process is None:
            return -1
        try:
            return process.close(timeout=timeout)
        except Exception:  # noqa: BLE001 - 清理阶段不能覆盖原错误
            return -1


class DSHSubagentRunner:
    """用 DSH SDK stdio runtime 无交互跑一个子代理，返回结构化结果。

    每个 ``run`` 启动一个独立的 ``dsh --profile sdk`` 进程；该 profile 使用宿主
    自己的模型凭据。权限沿用 DSH 的 ``DSH_PERMISSION_MODE`` / 配置，不传
    ``danger-full-access``；需要 unattended 权限时由调用方显式设置。
    """

    def __init__(self, definitions: Optional[Iterable[SubagentDefinition]] = None,
                 *, command: Any = "dsh", profile: Optional[str] = "sdk",
                 cwd: Any = None, provider: str = "deepseek-official",
                 model: str = "deepseek-flash",
                 reasoning_effort: Optional[str] = None,
                 max_tokens: Optional[int] = None,
                 permission_mode: Optional[str] = None,
                 timeout_s: float = 300.0, extra_args: Optional[Sequence[str]] = None,
                 env: Optional[Mapping[str, str]] = None,
                 dsh_home: Any = None, strict_json: bool = True):
        if isinstance(command, str):
            self.command = shlex.split(command)
        else:
            self.command = [str(x) for x in command]
        if not self.command:
            raise ValueError("dsh 命令不能为空")
        self.profile = profile
        self.cwd = str(cwd) if cwd is not None else None
        if self.cwd and not Path(self.cwd).is_dir():
            raise ValueError(f"cwd 不存在或不是目录：{self.cwd}")
        self.provider = str(provider)
        self.model = str(model)
        self.reasoning_effort = reasoning_effort
        self.max_tokens = max_tokens
        self.permission_mode = permission_mode
        self.timeout_s = max(0.1, float(timeout_s))
        self.extra_args = [str(x) for x in (extra_args or ())]
        self.env = dict(env or {})
        self.dsh_home = str(dsh_home) if dsh_home is not None else None
        self.strict_json = bool(strict_json)
        self.definitions: Dict[str, SubagentDefinition] = {}
        for definition in definitions or ():
            if definition.name in self.definitions:
                raise ValueError(f"subagent 重名：{definition.name}")
            self.definitions[definition.name] = definition

    def build_command(self, agent: str, *,
                      definition: Optional[SubagentDefinition] = None,
                      extra_args: Optional[Sequence[str]] = None) -> List[str]:
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError("agent 名不能为空")
        if definition is not None and definition.name != agent:
            raise ValueError(f"定义名 {definition.name!r} 与 agent {agent!r} 不一致")
        cmd = [*self.command]
        if self.profile:
            cmd.extend(["--profile", str(self.profile)])
        cmd.extend(self.extra_args)
        cmd.extend(str(x) for x in (extra_args or ()))
        return cmd

    def _env(self, overrides: Mapping[str, str]) -> Dict[str, str]:
        env = dict(os.environ)
        env.update(self.env)
        env.update({str(k): str(v) for k, v in overrides.items()})
        if self.dsh_home:
            env["DSH_HOME"] = self.dsh_home
        if self.permission_mode:
            env["DSH_PERMISSION_MODE"] = str(self.permission_mode)
        else:
            env.pop("DSH_PERMISSION_MODE", None)
        return env

    def run(self, agent: str, prompt: str, *,
            definition: Optional[SubagentDefinition] = None,
            cwd: Any = None, timeout_s: Optional[float] = None,
            json_schema: Optional[Mapping[str, Any]] = None,
            extra_args: Optional[Sequence[str]] = None,
            strict_json: Optional[bool] = None) -> Dict[str, Any]:
        """执行一个 DSH 子代理；任何失败都返回 ``{ok: False, error: ...}``。"""
        del json_schema  # DSH SDK 当前不暴露等价的结构化输出参数
        if not isinstance(prompt, str) or not prompt.strip():
            return {"ok": False, "subagent": agent, "error": "empty_prompt"}
        run_cwd = str(cwd) if cwd is not None else self.cwd
        if run_cwd and not Path(run_cwd).is_dir():
            return {"ok": False, "subagent": agent, "error": "cwd_missing",
                    "detail": run_cwd}
        try:
            command = self.build_command(agent, definition=definition,
                                         extra_args=extra_args)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "subagent": agent, "error": "bad_command",
                    "detail": str(exc)}
        timeout = self.timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        env = self._env({})
        started = time.time()
        process: Optional[_SdkProcess] = None
        try:
            try:
                process = _SdkProcess(command, cwd=run_cwd, env=env)
            except FileNotFoundError as exc:
                return {"ok": False, "subagent": agent, "error": "dsh_not_found",
                        "detail": str(exc)}
            except OSError as exc:
                return {"ok": False, "subagent": agent, "error": "dsh_error",
                        "detail": f"{type(exc).__name__}: {exc}"}
            chosen_model = (getattr(definition, "model", None)
                            if definition is not None else None) or self.model
            initialize: Dict[str, Any] = {
                "cwd": str(Path(run_cwd).resolve()) if run_cwd else os.getcwd(),
                "provider": self.provider,
                "model": chosen_model,
            }
            if self.reasoning_effort:
                initialize["reasoningEffort"] = self.reasoning_effort
            if self.max_tokens is not None:
                initialize["maxTokens"] = int(self.max_tokens)
            process.request("initialize", initialize, timeout)
            session_id = f"session-{uuid.uuid4()}"
            process.request("session/prompt", {
                "sessionId": session_id,
                "contentBlocks": [{"type": "text", "text": prompt}],
            }, timeout)
            process.request("session/wait", {"sessionId": session_id}, timeout)
            events = process.notifications
            exit_code = process.close(timeout=min(5.0, timeout))
            stderr_tail = process.stderr_tail()
            process = None
            text, reason = _assistant_result(events, session_id)
            if reason is not None and reason.get("kind") != "completed":
                return {
                    "ok": False, "subagent": agent, "error": "turn_failed",
                    "detail": reason, "session_id": session_id,
                    "duration_ms": int((time.time() - started) * 1000),
                }
            if not text.strip():
                return {
                    "ok": False, "subagent": agent, "error": "empty_output",
                    "session_id": session_id,
                    "duration_ms": int((time.time() - started) * 1000),
                }
            if exit_code not in (0, None):
                return {
                    "ok": False, "subagent": agent, "error": "nonzero_exit",
                    "exit_code": exit_code, "detail": stderr_tail,
                    "output": text, "session_id": session_id,
                    "duration_ms": int((time.time() - started) * 1000),
                }
            ok, output, error = _parse_result_payload(
                text, strict_json=self.strict_json if strict_json is None else strict_json)
            if not ok:
                return {
                    "ok": False, "subagent": agent, "error": error or "invalid_json",
                    "detail": _tail(text), "session_id": session_id,
                    "duration_ms": int((time.time() - started) * 1000),
                }
            result: Dict[str, Any] = {
                "ok": True, "subagent": agent, "output": output,
                "session_id": session_id,
                "duration_ms": int((time.time() - started) * 1000),
            }
            return result
        except TimeoutError:
            return {"ok": False, "subagent": agent, "error": "timeout",
                    "detail": f"超过 {timeout}s",
                    "duration_ms": int((time.time() - started) * 1000)}
        except _RpcError as exc:
            return {"ok": False, "subagent": agent, "error": "subagent_error",
                    "detail": str(exc), "rpc_code": exc.code,
                    "duration_ms": int((time.time() - started) * 1000)}
        except (OSError, ValueError) as exc:
            return {"ok": False, "subagent": agent, "error": "dsh_error",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "duration_ms": int((time.time() - started) * 1000)}
        finally:
            if process is not None:
                try:
                    process.close(timeout=2.0)
                except Exception:  # noqa: BLE001 - 清理阶段不能覆盖原错误
                    pass


class DSHSubagentBridge(SubagentBridge):
    """Hub 角色 ↔ DSH subagent 桥。

    复用 ``SubagentBridge`` 的 lead 扇出、校验、保序和失败汇总，只把默认执行器
    换成 ``DSHSubagentRunner``。
    """

    def __init__(self, roles: Iterable[Any], *,
                 definitions: Optional[Sequence[SubagentDefinition]] = None,
                 runner: Optional[Any] = None, lead: Any = None,
                 cwd: Any = None, max_workers: int = 4, max_tasks: int = 32,
                 max_prompt_chars: int = 200_000,
                 prompt_prefix: str = "",
                 runner_kwargs: Optional[Mapping[str, Any]] = None,
                 **runner_options: Any):
        if definitions is None:
            definitions = definitions_from_roles(_normalize_roles(roles))
        if runner is None:
            kwargs = dict(runner_kwargs or {})
            kwargs.update(runner_options)
            if cwd is not None:
                kwargs.setdefault("cwd", cwd)
            runner = DSHSubagentRunner(definitions, **kwargs)
        super().__init__(roles, definitions=definitions, runner=runner, lead=lead,
                         cwd=cwd, max_workers=max_workers, max_tasks=max_tasks,
                         max_prompt_chars=max_prompt_chars,
                         prompt_prefix=prompt_prefix, platform="DeepSeek Harness")


def definitions_from_roles(roles: Iterable[Any], **kwargs: Any
                           ) -> List[SubagentDefinition]:
    """把角色表转成 DSH subagent 定义（提示词明确平台为 DeepSeek Harness）。"""
    kwargs.pop("platform", None)
    return _claude_definitions_from_roles(roles, platform="DeepSeek Harness", **kwargs)


def _dsh_code_review_suffix(capability: str) -> str:
    boundary = ("- 评审只读：不改目标仓库、不联网。" if capability == "reviewer"
                else "- 只在 params.repo_root 内运行测试；不改目标仓库、不联网。")
    return (
        "## 执行方式（确定性能力）\n"
        "不要手写/猜测结果；把当前任务 JSON 里的 `params` 通过 stdin 交给确定性实现，"
        "并把它 stdout 的 JSON 原样作为最终答案：\n\n"
        f"    python -m multi_agent.integrations.dsh_subagents exec "
        f"--capability {capability} --action <action> --params-file - --json\n\n"
        f"{boundary}\n"
        "- 命令 stdout 是 JSON；即使结果里 `ok=false` 也要原样返回那个 JSON，不要重试编造。\n"
        "- 若 `python` 不存在改用 `python3`；若提示找不到 multi_agent，"
        "把 PYTHONPATH 指向 multi-agent 仓库根目录后重试一次。\n"
    )


def code_review_definitions(*, model: Optional[str] = None
                            ) -> List[SubagentDefinition]:
    """代码评审/测试角色对应的 DSH 子代理定义。"""
    roles = [
        {"name": "reviewer",
         "actions": ["plan", "review_group", "merge", "review"],
         "description": "评审员：只审本次变更集（plan → review_group → merge），默认 0 token"},
        {"name": "tester", "actions": ["run"],
         "description": "测试执行官：在目标仓库里运行项目自带测试并返回结构化结果"},
    ]
    return definitions_from_roles(
        roles, tools=CODE_REVIEW_TOOLS, model=model,
        name_map={"reviewer": "code-reviewer", "tester": "code-tester"},
        prompt_suffixes={"reviewer": _dsh_code_review_suffix("reviewer"),
                         "tester": _dsh_code_review_suffix("tester")},
    )


def local_action(capability: str, action: str,
                 params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """DSH 子代理侧的确定性能力入口（复用与 Claude 适配相同的实现）。"""
    return _claude_local_action(capability, action, params)


def _main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m multi_agent.integrations.dsh_subagents",
        description="DeepSeek Harness subagent 适配：子代理侧执行确定性能力")
    sub = ap.add_subparsers(dest="cmd", required=True)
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
            sys.stdout.write(json.dumps(
                {"ok": False, "error": "bad_params", "detail": err},
                ensure_ascii=False) + "\n")
            return 2
        out = local_action(args.capability, args.action, params)
        sys.stdout.write(json.dumps(
            out, ensure_ascii=False, indent=2 if args.json else None) + "\n")
        return 0
    return 2


__all__ = ["DSHSubagentRunner", "DSHSubagentBridge", "DSHChatSession",
           "SubagentDefinition", "definitions_from_roles",
           "code_review_definitions", "local_action"]


if __name__ == "__main__":
    raise SystemExit(_main())
