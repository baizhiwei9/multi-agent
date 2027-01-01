"""统一模型调用层：一个动作 `llm/chat`，两种后端（HTTP / MCP），默认不烧 token。

为什么单独抽一层
--------------
之前三处模型调用各写各的（`audit.py::llm_from_env`、`game_server_spec.py` 的
`GAME_TEST_LLM_URL`、`adversary.py::decide` 复用前者），都读环境变量、都要自己处理
"没配怎么办""回包解析失败怎么办"。换一个端点就要改三处。

统一之后：

    流水线步骤：{"capability": "llm", "action": "chat",
                "params": {"prompt": "...", "system": "...", "backend": "http"}}

调用方只认 `llm/chat`，后端怎么连是环境变量的事。

两种后端
-------
| backend | 配置 | 说明 |
|---|---|---|
| `http` | `LLM_URL`（或复用 `AUDIT_LLM_URL`）、`LLM_MODEL`、`LLM_TOKEN` | OpenAI 兼容 `/v1/chat/completions` |
| `mcp`  | `LLM_MCP_COMMAND`、`LLM_MCP_TOOL` | 起一个 MCP server 子进程，`tools/call` 一问一答 |

选后端的优先级：参数 `backend` → 环境变量 `LLM_BACKEND` → 有 `LLM_MCP_COMMAND` 就用 mcp → 否则 http。

三条硬规矩
----------
1. **失败不炸链**：任何异常（没配、超时、回包解析失败）都返回 `degraded=True` + `reason`，
   由调用方决定降级（例如退回规则模板），绝不让整条流水线失败；
2. **限额在 limits 里**：`llm.max_prompt_chars` / `max_output_chars` / `timeout_s`，
   超了截断并标记，不静默放过；
3. **不写仓库**：本层只出文本。要改代码，让模型产 `edits` JSON，由零 token 的
   apply/语法/回放门去落地（见 `integrations/game_server_bugfix.py` 的 `propose`）。

MCP 的成本要说清
--------------
`mcp` 后端每次调用会起一个子进程（`MCPClient.start` → `tools/call` → `close`），
适合"一次问答"，不适合高频短调用；要高频就把 MCP server 挂在 `mcp-agent` 上常驻，
再用 Hub 路由（见 `multi_agent/mcp.py::MCPAgent`）。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

LLM_ACTIONS = ("chat",)

#: 模型调用的旁路记录器（cost / runtime_trace 用）。不影响主流程；sink 异常吞掉。
_USAGE_SINKS: List[Callable[[Dict[str, Any]], None]] = []


def add_usage_sink(fn: Callable[[Dict[str, Any]], None]) -> None:
    if fn not in _USAGE_SINKS:
        _USAGE_SINKS.append(fn)


def remove_usage_sink(fn: Callable[[Dict[str, Any]], None]) -> None:
    try:
        _USAGE_SINKS.remove(fn)
    except ValueError:
        pass


def emit_usage(event: Dict[str, Any]) -> None:
    """把一次模型调用的 usage 发给所有旁路记录器；任何记录失败不影响调用。"""
    try:
        from ..observability.usage_context import current
        for key, value in current().items():
            event.setdefault(key, value)
    except Exception:  # noqa: BLE001 - 上下文只用于记账，不能影响调用
        pass
    for fn in list(_USAGE_SINKS):
        try:
            fn(event)
        except Exception:
            pass


def _persist_usage(event: Dict[str, Any]) -> None:
    """默认旁路：把每次模型调用追加进按天账本（跨进程累计费用）。"""
    try:
        from ..observability.usage_store import record
        record(event)
    except Exception:
        pass


# 记账是旁路：写盘失败也不影响模型调用。测试可用 MULTI_AGENT_USAGE_DISABLE=1 关闭。
add_usage_sink(_persist_usage)
#: 只读工具的前缀名单：名字命中就走并发（调用方可用 `readonly_tools` / `write_tools` 覆盖）。
#: 只收“看一眼”类动词，不收 check/diff/run 这类可能执行命令的。
_READONLY_PREFIXES = ("read", "search", "get", "list", "query", "fetch", "lookup",
                      "scan", "describe", "inspect", "peek", "stat", "grep", "glob")

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_CONFIG_REL = os.path.join("config", "llm.json")
_LOCAL_CONFIG = "llm.local.json"   # 与主配置同目录，不进仓库，专门放 Key
_APP_OVERLAY_ENV = "MULTI_AGENT_LLM_LOCAL"   # 项目/app 私有的额外覆盖文件
_BUILTIN_CONFIG = {
    "enabled": False,
    "default": {"backend": "http", "url": "", "model": "", "token": "",
                "timeout_s": 120},
    "profiles": {},
    "mcp": {"command": "", "tool": ""},
}


def config_path() -> str:
    """模型配置文件位置：`MULTI_AGENT_LLM_CONFIG` → 仓库 `config/llm.json`。"""
    env = os.environ.get("MULTI_AGENT_LLM_CONFIG")
    if env:
        return env
    return os.path.join(_REPO_ROOT, _CONFIG_REL)


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """逐键合并；`default` / `mcp` 深一层，`profiles` 深两层（按 profile 名合并）。"""
    out = dict(base)
    for key, value in extra.items():
        if key in ("default", "mcp") and isinstance(value, dict):
            out[key] = {**(out.get(key) or {}), **value}
        elif key == "profiles" and isinstance(value, dict):
            profiles = dict(out.get("profiles") or {})
            for name, prof in value.items():
                if isinstance(prof, dict):
                    profiles[name] = {**(profiles.get(name) or {}), **prof}
                else:
                    profiles[name] = prof
            out["profiles"] = profiles
        else:
            out[key] = value
    return out


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    """读模型配置：内置默认 ← `config/llm.json` ← 同目录 `llm.local.json`
    ← `MULTI_AGENT_LLM_LOCAL` 指定的 app 私有覆盖文件。

    本地覆盖文件的用途是**直接填 Key**：主配置里 `token` 写 `${ENV:LLM_TOKEN}` 占位，
    真正的 Key 放 `config/llm.local.json`（已在 `.gitignore`），不用 export、也不会误提交。
    也可以反过来——主配置留空、只在本地文件里写 `{"profiles": {"chat": {"token": "sk-..."}}}`。

    显式传 `path` 时不合并同目录本地文件（测试与多环境切换用）；app 私有覆盖
    仍由 `MULTI_AGENT_LLM_LOCAL` 显式指定。
    """
    target = path or config_path()
    out: Dict[str, Any] = {}
    for key, value in _BUILTIN_CONFIG.items():
        out[key] = dict(value) if isinstance(value, dict) else value
    out = _merge(out, _read_json(target))

    local = ""
    if not path:
        local = os.path.join(os.path.dirname(os.path.abspath(target)), _LOCAL_CONFIG)
        if os.path.isfile(local):
            out = _merge(out, _read_json(local))
        else:
            local = ""
    extra = ""
    overlay = os.environ.get(_APP_OVERLAY_ENV)
    if overlay:
        extra = os.path.abspath(os.path.expanduser(overlay))
        if os.path.isfile(extra):
            out = _merge(out, _read_json(extra))
        else:
            extra = ""
    out["_path"] = target
    out["_local_path"] = local
    out["_app_local_path"] = extra
    return out


def _deref(value: Any) -> str:
    """`${ENV:VAR}` → 环境变量值；其它原样返回（所以可以直接填 Key）。"""
    if not isinstance(value, str):
        return "" if value is None else str(value)
    text = value.strip()
    if text.startswith("${ENV:") and text.endswith("}"):
        name = text[6:-1].strip()
        return os.environ.get(name, "")
    return text


def _resolve_token(value: Any) -> Tuple[str, str]:
    """返回 `(Key, 来源)`。来源取值：`inline`（配置文件里直接写）/ `env:VAR` / `none`。"""
    raw = _deref(value).strip()
    if not raw:
        return "", "none"
    text = str(value).strip() if isinstance(value, str) else ""
    if text.startswith("${ENV:"):
        name = text[6:-1].strip()
        return raw, f"env:{name}"
    return raw, "inline"


def profile_config(name: str = "chat") -> Dict[str, Any]:
    """`default` + `profiles[name]` 合并并解引用；返回 `{backend,url,model,token,token_source,...}`。

    `token` **留空**（没填 / 空串）时按顺序回落 `LLM_TOKEN` / `AUDIT_LLM_TOKEN`（兼容旧部署）。
    但显式写了 `${ENV:X}` 而 X 没设时**不回退**：那是有意指定的一家 Key，拿别家 Key 去打
    这家端点只会 401，还可能把 A 家的 Key 发给 B 家。此时 `token_missing_env` 标出缺的变量名，
    由 `resolve()` 直接降级并说明原因。
    """
    cfg = load_config()
    merged = dict(cfg.get("default") or {})
    prof = (cfg.get("profiles") or {}).get(name)
    if isinstance(prof, dict):
        merged.update({k: v for k, v in prof.items() if not str(k).startswith("_")})
    raw_token = merged.get("token")
    token, token_source = _resolve_token(raw_token)
    #: 只看 **profile 自己** 写的 token：default 里的 `${ENV:LLM_TOKEN}` 是全局兜底，
    #: 它没设时仍按老规矩回落 LLM_TOKEN / AUDIT_LLM_TOKEN；profile 显式写的那一家才严格。
    declared_env = ""
    own_token = prof.get("token") if isinstance(prof, dict) else None
    if isinstance(own_token, str):
        text = own_token.strip()
        if text.startswith("${ENV:") and text.endswith("}"):
            declared_env = text[6:-1].strip()
    token_missing_env = declared_env if (declared_env and not token) else ""
    if not token and not token_missing_env:
        for var in ("LLM_TOKEN", "AUDIT_LLM_TOKEN"):
            if os.environ.get(var):
                token, token_source = os.environ[var], f"env:{var}"
                break
    url = _deref(merged.get("url")) or os.environ.get("LLM_URL") or os.environ.get("AUDIT_LLM_URL") or ""
    out = {
        "backend": str(_deref(merged.get("backend")) or "http").lower(),
        "url": url,                      # 配置留空时由 env 提供：status 与实际调用必须一致
        "model": _deref(merged.get("model")),
        "token": token,
        "token_source": token_source,
        #: 非空表示配置里写了 `${ENV:名字}` 但环境变量没设 —— 这一档不回退别家 Key。
        "token_missing_env": token_missing_env,
        "timeout_s": merged.get("timeout_s"),
        "max_tokens": merged.get("max_tokens"),
        #: 推理强度（可选，配置驱动）：`reasoning_effort` 是 OpenAI 系字段；
        #: `reasoning` / `thinking` 是各家网关的写法。**都不写就不发**，保持旧行为。
        "reasoning_effort": merged.get("reasoning_effort"),
        "reasoning": merged.get("reasoning") if isinstance(merged.get("reasoning"), dict) else None,
        "thinking": merged.get("thinking") if isinstance(merged.get("thinking"), dict) else None,
    }
    mcp = cfg.get("mcp") or {}
    out["command"] = _deref(mcp.get("command"))
    out["tool"] = _deref(mcp.get("tool"))
    return out


def describe_config() -> Dict[str, Any]:
    """给 CLI / 文档用：哪些 profile 配了端点、Key 从哪来（**不回显 Key**）。"""
    cfg = load_config()
    profiles: Dict[str, Any] = {}
    for name in sorted(set(list((cfg.get("profiles") or {}).keys()) + ["chat"])):
        prof = profile_config(name)
        profiles[name] = {
            "backend": prof["backend"],
            "url": prof["url"],
            "model": prof["model"],
            "token_env": ("configured" if prof["token"] else ""),
            "token_source": prof["token_source"],
            "token_missing_env": prof.get("token_missing_env") or "",
        }
    return {"path": cfg.get("_path"), "local_path": cfg.get("_local_path") or "",
            "enabled": bool(cfg.get("enabled")),
            "profiles": profiles,
            "mcp": {"command": bool(profile_config()["command"]),
                    "tool": bool(profile_config()["tool"])}}


def status() -> Dict[str, Any]:
    """自检入口（CLI `llm-status`）：配置在哪、本地 Key 文件有没有、谁配齐了。

    只报"有没有 / 从哪来"，不回显 Key 本身。
    """
    info = describe_config()
    ready = [n for n, p in info["profiles"].items()
             if p["url"] and not p.get("token_missing_env")]
    info["ready_profiles"] = ready
    #: 显式写了 `${ENV:X}` 但 X 没设的档：端点是有的，但调用会直接降级
    info["missing_token_env"] = {n: p["token_missing_env"]
                                 for n, p in info["profiles"].items()
                                 if p.get("token_missing_env")}
    info["hint"] = (
        "没有可用端点：把 url/model 填进 config/llm.json，Key 写 config/llm.local.json"
        "（或 export LLM_TOKEN）；也可以在 llm.local.json 里整块覆盖 profiles.chat。"
    )
    return info


def _limits():
    from ..limits import load_limits

    return load_limits().llm


# ═══════════════════════════════════════════════════════════ 后端
def http_caller(url: Optional[str] = None, model: Optional[str] = None,
                token: Optional[str] = None,
                timeout: Optional[float] = None,
                profile: str = "chat") -> Optional[Callable[[str], str]]:
    """OpenAI 兼容端点的调用器。

    取值优先级：显式参数 → 配置文件 `profiles[name]` → 旧环境变量
    （`LLM_URL` / `AUDIT_LLM_URL`）。Key 只从 `${ENV:...}` 或环境变量取，配置文件里不存明文。
    """
    cfg = profile_config(profile)
    url = url or cfg.get("url") or os.environ.get("LLM_URL") or os.environ.get("AUDIT_LLM_URL")
    if not url:
        return None
    url = _normalize_url(url)
    model = (model or cfg.get("model") or os.environ.get("LLM_MODEL")
             or os.environ.get("AUDIT_LLM_MODEL", ""))
    token = token or cfg.get("token")
    if not token and not cfg.get("token_missing_env"):
        token = os.environ.get("LLM_TOKEN") or os.environ.get("AUDIT_LLM_TOKEN", "")
    if not token and cfg.get("token_missing_env"):
        # 这一档显式指定了自家 Key 而它没配：别拿 LLM_TOKEN 顶上（跨家 Key 必 401）
        return None
    timeout = float(timeout or _limits().timeout_s)
    temperature = cfg.get("temperature")   # 不填就用端点默认；填了才发，避免改变旧行为
    #: 推理强度：配置里写了才发。各家字段不同（OpenAI `reasoning_effort`、
    #: 部分网关 `reasoning` / `thinking`），这里只"照配置发"，不猜端点认什么。
    reasoning_fields: Dict[str, Any] = {}
    if cfg.get("reasoning_effort"):
        reasoning_fields["reasoning_effort"] = str(cfg["reasoning_effort"])
    if isinstance(cfg.get("reasoning"), dict) and cfg["reasoning"]:
        reasoning_fields["reasoning"] = dict(cfg["reasoning"])
    if isinstance(cfg.get("thinking"), dict) and cfg["thinking"]:
        reasoning_fields["thinking"] = dict(cfg["thinking"])
    #: 端点不认识推理字段会回 400/422：去掉重发一次，并记住该档不支持（一次探测长期生效）
    _bad = getattr(http_caller, "_reasoning_unsupported", None)
    if _bad is None:
        _bad = set()
        http_caller._reasoning_unsupported = _bad
    if profile in _bad:
        reasoning_fields = {}

    def _post(payload: Dict[str, Any]) -> Any:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))

    def _call(prompt: str) -> str:
        payload = {"model": model, "stream": False,
                   "messages": [{"role": "user", "content": prompt}]}
        if temperature is not None:
            try:
                payload["temperature"] = float(temperature)
            except (TypeError, ValueError):
                pass
        if cfg.get("max_tokens") is not None:
            try:
                payload["max_tokens"] = int(cfg["max_tokens"])
            except (TypeError, ValueError):
                pass
        payload.update({} if profile in _bad else reasoning_fields)
        try:
            data = _post(payload)
        except Exception as e:                                  # noqa: BLE001
            code = getattr(e, "code", None)
            if not reasoning_fields or code not in (400, 422):
                raise
            _bad.add(profile)
            for key in reasoning_fields:
                payload.pop(key, None)
            data = _post(payload)
        _call.last_usage = _usage_of(data)      # 给 chat() 读，验证缓存命中率
        msg = (((data.get("choices") or [{}])[0]) or {}).get("message") or {}
        # 推理过程文本（DeepSeek `reasoning_content` / 网关 `reasoning`），留给上层落盘核查
        _call.last_reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        try:
            return str(msg["content"])
        except (KeyError, TypeError):
            return json.dumps(data, ensure_ascii=False)
    return _call


def _usage_of(data: Any) -> Dict[str, int]:
    """把各家回包的 usage 归一成 {prompt_tokens, completion_tokens, cached_tokens}。

    前缀缓存是**服务端**自动做的；这里只读命中字段，用来验证“有没有真的命中”：
    - DeepSeek: usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - OpenAI:   usage.prompt_tokens_details.cached_tokens
    - 其它:     usage.cache_hit_tokens（容错）
    读不到就返回空 dict，不编数字。
    """
    raw = (data or {}).get("usage") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    details = raw.get("prompt_tokens_details") or {}
    cached = raw.get("prompt_cache_hit_tokens")
    if cached is None and isinstance(details, dict):
        cached = details.get("cached_tokens")
    if cached is None:
        cached = raw.get("cache_hit_tokens")
    out: Dict[str, int] = {}
    for key, val in (("prompt_tokens", raw.get("prompt_tokens")),
                     ("completion_tokens", raw.get("completion_tokens")),
                     ("cached_tokens", cached)):
        try:
            if val is not None:
                out[key] = int(val)
        except (TypeError, ValueError):
            continue
    miss = raw.get("prompt_cache_miss_tokens")
    try:
        if miss is not None:
            out["cache_miss_tokens"] = int(miss)
    except (TypeError, ValueError):
        pass
    return out


def _normalize_url(url: str) -> str:
    """容错：给 base_url 也认，自动补 `/v1/chat/completions`。"""
    u = str(url).strip().rstrip("/")
    if u.endswith("/chat/completions"):
        return u
    if u.endswith("/v1"):
        return u + "/chat/completions"
    return u + "/v1/chat/completions" if "/v1" not in u else u


def mcp_caller(command: Optional[str] = None, tool: Optional[str] = None,
               timeout: Optional[float] = None) -> Optional[Callable[[str], str]]:
    """MCP stdio server 的调用器：`tools/call` 一个工具，取回文本。"""
    cfg = profile_config()
    command = command or cfg.get("command") or os.environ.get("LLM_MCP_COMMAND")
    tool = tool or cfg.get("tool") or os.environ.get("LLM_MCP_TOOL")
    if not command or not tool:
        return None
    timeout = float(timeout or _limits().timeout_s)

    def _call(prompt: str) -> str:
        from .mcp import MCPClient

        client = MCPClient(command, timeout=min(30.0, timeout))
        try:
            client.start()
            res = client.call_tool(tool, {"prompt": prompt})
            return _text_from_mcp(res)
        finally:
            client.close()
    return _call


def _text_from_mcp(res: Any) -> str:
    if isinstance(res, str):
        return res
    if isinstance(res, dict):
        blocks = res.get("content")
        if isinstance(blocks, list):
            parts = [str(b.get("text") or "") for b in blocks
                     if isinstance(b, dict) and b.get("type", "text") == "text"]
            if any(parts):
                return "\n".join(p for p in parts if p)
        for key in ("text", "output", "result", "message"):
            if isinstance(res.get(key), str):
                return res[key]
    return json.dumps(res, ensure_ascii=False)


def resolve(params: Optional[Dict[str, Any]] = None,
            caller: Optional[Callable[[str], str]] = None
            ) -> Tuple[Optional[Callable[[str], str]], str, str]:
    """决定这次走哪个后端：返回 `(调用器, 后端名, 说明)`；调用器为 None 表示没配。"""
    if callable(caller):
        return caller, "injected", ""
    p = params or {}
    profile = str(p.get("profile") or "chat")
    prof = profile_config(profile)
    backend = str(p.get("backend") or prof.get("backend")
                  or os.environ.get("LLM_BACKEND") or "").strip().lower()
    if not backend:
        backend = "mcp" if (prof.get("command") or os.environ.get("LLM_MCP_COMMAND")) else "http"
    if backend == "mcp":
        fn = mcp_caller(p.get("command"), p.get("tool"), p.get("timeout_s"))
        if fn is None:
            return None, "mcp", "mcp 后端未配置：config/llm.json 的 mcp.command+tool，或 LLM_MCP_*"
        return fn, "mcp", ""
    missing_env = str(prof.get("token_missing_env") or "")
    if missing_env and not p.get("token"):
        return None, "http", (f"Key 未配置：profiles.{profile}.token 引用了 ${{ENV:{missing_env}}}，"
                              "但环境变量没设；这一档显式指定了自己的 Key，不回退 LLM_TOKEN"
                              "（避免把别家 Key 发到这家端点）")
    fn = http_caller(p.get("url"), p.get("model"), p.get("token"), p.get("timeout_s"),
                     profile=profile)
    if fn is None:
        return None, "http", (f"端点未配置：config/llm.json 的 profiles.{profile}.url，"
                             "或 LLM_URL / AUDIT_LLM_URL")
    return fn, "http", ""


# ═══════════════════════════════════════════════════════════ 动作
def _budget_route(p: Dict[str, Any]) -> Dict[str, Any]:
    """调用前的预算钩子：读缓存的预算快照，决定这一档是否降档 / 跳过。

    预算模块不可用（导入失败、配置坏掉）时一律不改档，不拦模型调用。
    """
    profile = str(p.get("profile") or "chat")
    try:
        from ..observability import budget
        return budget.route(profile, p)
    except Exception:  # noqa: BLE001
        return {"profile": profile, "requested": profile, "mode": "",
                "action": "none", "reason": ""}


def _budget_fields(route: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "profile": str(route.get("profile") or ""),
        "profile_requested": str(route.get("requested") or ""),
        "budget_mode": str(route.get("mode") or ""),
        "budget_action": str(route.get("action") or "none"),
    }


def chat(params: Optional[Dict[str, Any]] = None,
         ctx: Optional[Dict[str, Any]] = None,
         caller: Optional[Callable[[str], str]] = None) -> Dict[str, Any]:
    """`llm/chat`：一次问答。失败一律 `degraded=True`，由调用方决定怎么降级。

    带 `tools` 时走工具调用循环（function call）：模型要调工具就本地执行，结果以
    `role="tool"` 回给模型，最多 `max_tool_rounds` 轮（默认 4），超了截断并标记。
    工具实现由调用方通过 `tool_impls`（名字 → `callable(args) -> 可 JSON 化结果`）注入，
    本层不决定模型能碰什么，只管收发与边界。
    """
    p = dict(params or {})
    prompt = str(p.get("prompt") or p.get("text") or "")
    if not prompt.strip():
        return _fail("prompt 为空", "none")
    # 启动预算钩子：按当前预算模式决定这一档降档（economy/critical）或跳过（critical 的非必需档）
    route = _budget_route(p)
    if route.get("action") == "skip":
        res = _fail(route.get("reason") or "预算模式暂停该档位调用", "budget")
        res.update(_budget_fields(route))
        return res
    if route.get("action") == "downgrade":
        p["profile"] = route["profile"]
    try:
        lim = _limits()
        max_prompt, max_out = int(lim.max_prompt_chars), int(lim.max_output_chars)
    except Exception:  # noqa: BLE001 - 限额文件坏了也不能让调用失败
        max_prompt, max_out = 8000, 8000

    prompt_cut = len(prompt) > max_prompt
    prompt = prompt[:max_prompt]
    system = str(p.get("system") or "").strip()
    full = f"{system}\n\n{prompt}" if system else prompt

    tools = p.get("tools") or []
    if isinstance(tools, (list, tuple)) and tools:
        out = _chat_with_tools(p, prompt, system, list(tools),
                               p.get("tool_impls") or {}, p.get("tool_caller"),
                               max_out, prompt_cut)
        out.update(_budget_fields(route))
        return out

    fn, backend, note = resolve(p, caller)
    if fn is None:
        return _fail(note or "未配置模型端点", backend, prompt_cut)

    started = time.perf_counter()
    try:
        text = fn(full)
    except urllib.error.HTTPError as e:
        return _fail(f"HTTP {e.code}：{_short(e.read())}", backend, prompt_cut)
    except urllib.error.URLError as e:
        return _fail(f"连不上端点：{e.reason}", backend, prompt_cut)
    except Exception as e:  # noqa: BLE001 - 模型调用失败不炸流水线
        return _fail(f"{type(e).__name__}: {e}", backend, prompt_cut)

    text = str(text or "")
    out_cut = len(text) > max_out
    kept = text[:max_out]
    usage = getattr(fn, "last_usage", None) or {}
    model_used = str(p.get("model") or os.environ.get("LLM_MODEL")
                     or os.environ.get("AUDIT_LLM_MODEL") or "")
    if not model_used:
        try:
            model_used = str(profile_config(str(p.get("profile") or "chat")).get("model") or "")
        except Exception:  # noqa: BLE001 - 配置读不到不影响主流程
            model_used = ""
    if model_used and isinstance(usage, dict):
        usage.setdefault("model", model_used)
    try:
        emit_usage({
            "caller": str(p.get("caller") or getattr(caller, "__name__", "") or ""),
            "profile": str(p.get("profile") or "chat"),
            "backend": backend,
            "model": model_used,
            "usage": usage if isinstance(usage, dict) else {},
            "ok": bool(kept.strip()),
            "degraded": False,
            "elapsed_s": round(time.perf_counter() - started, 3),
            "prompt_chars": len(full),
            "response_chars": len(kept),
            "prompt_head": full[:300],
            "response_head": kept[:300],
            "budget_mode": str(route.get("mode") or ""),
            "budget_action": str(route.get("action") or "none"),
            "profile_requested": str(route.get("requested") or ""),
        })
    except Exception:  # noqa: BLE001 - 记账异常不能打断模型调用
        pass
    return {
        "usage": usage,
        "cached_tokens": int(usage.get("cached_tokens") or 0),
        "ok": bool(kept.strip()),
        "text": kept,
        "chars": len(kept),
        "est_tokens": int((len(full) + len(kept)) * 0.75),
        "usage": usage,
        "backend": backend,
        "model": model_used,
        "truncated": prompt_cut or out_cut,
        "prompt_truncated": prompt_cut,
        "output_truncated": out_cut,
        "degraded": False,
        "reason": "",
        **_budget_fields(route),
    }


def _tool_resolve(p: Dict[str, Any],
                  tool_caller: Optional[Callable[..., Dict[str, Any]]]
                  ) -> Tuple[Optional[Callable[..., Dict[str, Any]]], str, str]:
    """工具模式的收发器：注入优先，其次用配置里的 http 端点。"""
    if callable(tool_caller):
        return tool_caller, "injected", ""
    profile = str(p.get("profile") or "chat")
    prof = profile_config(profile)
    url = str(p.get("url") or prof.get("url") or "").strip()
    if not url:
        return None, "http", (f"工具模式需要端点：config/llm.json 的 profiles.{profile}.url，"
                             "或由调用方传 tool_caller（测试/示例用）")
    model = str(p.get("model") or prof.get("model") or "")
    token = str(p.get("token") or prof.get("token") or "")
    missing_env = str(prof.get("token_missing_env") or "")
    if not token and missing_env and not p.get("token"):
        return None, "http", (f"Key 未配置：profiles.{profile}.token 引用了 ${{ENV:{missing_env}}}，"
                              "但环境变量没设；这一档显式指定了自己的 Key，不回退 LLM_TOKEN")
    timeout = float(p.get("timeout_s") or _limits().timeout_s)

    def _call(messages, tools) -> Dict[str, Any]:
        body = json.dumps({"model": model, "messages": messages, "tools": tools,
                           "stream": False}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(_normalize_url(url), data=body, method="POST",
                                     headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        return {"content": msg.get("content") or "",
                "tool_calls": msg.get("tool_calls") or []}

    return _call, "http", ""


#: 收尾注入的默认指令（项目可用 `wrap_up.by_role` 或 `wrap_up.instruction` 覆盖）。
#: 目标是让模型把已有证据转成结论，而不是在轮次用尽时被截断、留一堆 trace 没结论。
WRAP_UP_INSTRUCTION = (
    "（框架指令）工具调用额度即将用尽。不要再调用任何工具，直接基于上面已经拿到的"
    "信息给出最终结论：结论 + 依据（引用已取到的数据/字段）+ 不确定处写明缺口。"
)


def _chat_with_tools(p: Dict[str, Any], prompt: str, system: str,
                     tools: List[Dict[str, Any]], impls: Dict[str, Any],
                     tool_caller: Optional[Callable[..., Dict[str, Any]]],
                     max_out: int, prompt_cut: bool) -> Dict[str, Any]:
    """有界工具调用循环。四类异常都降级成工具结果回给模型，不炸整轮。"""
    try:
        max_rounds = max(0, int(p.get("max_tool_rounds") or 4))
    except (TypeError, ValueError):
        max_rounds = 4
    wrap = p.get("wrap_up") or {}
    wrap_enabled = bool(wrap.get("enabled"))
    try:
        reserve = int(wrap.get("reserve_rounds", 1) or 0)
    except (TypeError, ValueError):
        reserve = 1
    wrap_instruction = str(wrap.get("instruction") or WRAP_UP_INSTRUCTION)
    wrap_at = 0            # 第几轮触发的收尾（0 = 未触发）
    wrap_injected = False
    fn, backend, note = _tool_resolve(p, tool_caller)
    if fn is None:
        return _fail(note or "工具模式未配置端点", backend, prompt_cut)

    messages: List[Dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    trace: List[Dict[str, Any]] = []
    parallel_used = 0        # 真正发生过并发的轮数（用来证明开关生效，不是“声明并行”
    calls_total = 0          # 工具调用总数（含串行执行的）

    for round_no in range(max_rounds + 1):
        offer = tools
        # 收尾注入：剩余轮次 <= reserve 时**不再给工具**，并把指令写进 system（
        # 追加到已有 system 后而不是插一条新 system，避免部分端点拒收中途 system）。
        if wrap_enabled and round_no < max_rounds and (max_rounds - round_no) <= reserve:
            offer = []
            if not wrap_injected:
                if messages and messages[0].get("role") == "system":
                    messages[0] = {"role": "system",
                                   "content": str(messages[0].get("content") or "")
                                              + "\n\n" + wrap_instruction}
                else:
                    messages.insert(0, {"role": "system", "content": wrap_instruction})
                wrap_injected = True
                wrap_at = round_no
        try:
            resp = fn(messages, offer) or {}
        except urllib.error.HTTPError as e:
            return _fail(f"HTTP {e.code}：{_short(e.read())}", backend, prompt_cut, trace)
        except urllib.error.URLError as e:
            return _fail(f"连不上端点：{e.reason}", backend, prompt_cut, trace)
        except Exception as e:  # noqa: BLE001
            return _fail(f"{type(e).__name__}: {e}", backend, prompt_cut, trace)

        content = str(resp.get("content") or "")
        calls = resp.get("tool_calls") or []
        if not calls:
            kept = content[:max_out]
            return {"ok": bool(kept.strip()), "text": kept, "chars": len(kept),
                    "est_tokens": int((len(prompt) + len(kept)) * 0.75),
                    "backend": backend, "model": str(p.get("model") or ""),
                    "truncated": prompt_cut or len(content) > max_out,
                    "prompt_truncated": prompt_cut,
                    "output_truncated": len(content) > max_out,
                    "degraded": False, "reason": "",
                    "tool_parallel": parallel_used, "tool_calls": calls_total,
                    "tool_rounds": round_no, "tool_trace": trace,
                    "wrap_up": wrap_at,
                    "tools_offered": [str((t.get("function") or {}).get("name"))
                                      for t in offer]}

        if round_no >= max_rounds:
            kept = content[:max_out]
            return {"ok": bool(kept.strip()), "text": kept, "chars": len(kept),
                    "est_tokens": 0, "backend": backend, "model": str(p.get("model") or ""),
                    "truncated": True, "prompt_truncated": prompt_cut,
                    "output_truncated": False, "degraded": True,
                    "reason": f"超过工具轮次上限 {max_rounds}，停止调用",
                    "tool_rounds": round_no, "tool_trace": trace,
                    "wrap_up": wrap_at,
                    "tools_offered": [str((t.get("function") or {}).get("name"))
                                      for t in offer]}

        messages.append({"role": "assistant", "content": content, "tool_calls": calls})
        batch = _exec_calls(calls, impls, round_no, p)
        calls_total += len(calls)
        if batch["parallel"]:
            parallel_used += 1
        for item in batch["items"]:
            name, args, call_id = item["name"], item["args"], item["call_id"]
            outcome = item["outcome"]
            text_out = json.dumps(outcome, ensure_ascii=False, default=str)
            failed = isinstance(outcome, dict) and bool(outcome.get("error"))
            trace.append({"round": round_no, "tool": name, "args": args,
                          "ok": not failed, "result_chars": len(text_out),
                          "parallel": bool(item["parallel"]),
                          "error": (outcome.get("error") if isinstance(outcome, dict) else "")})
            messages.append({"role": "tool", "tool_call_id": call_id,
                             "content": text_out[:2000]})

    return _fail("工具循环异常结束", backend, prompt_cut, trace)


def _parallel_plan(p: Dict[str, Any]) -> Dict[str, Any]:
    """同轮工具调用的并行口径：`parallel_tools` = 最大并发数（1=串行，默认）。

    只并发“只读”工具；`only_readonly=False` 时连写工具也并发（调用方显式承担竞态）。
    `readonly_tools` 给了就只认名单，`write_tools` 命中一律串行。
    """
    try:
        workers = int(p.get("parallel_tools") or 1)
    except (TypeError, ValueError):
        workers = 1
    ro, wr = p.get("readonly_tools"), p.get("write_tools")
    return {"workers": max(1, min(workers, 8)),
            "only_readonly": bool(p.get("only_readonly", True)),
            "readonly": set(map(str, ro)) if isinstance(ro, (list, tuple)) else None,
            "write": set(map(str, wr)) if isinstance(wr, (list, tuple)) else set()}


def _split_call(call: Any, idx: int, round_no: int) -> Dict[str, Any]:
    """把一条 tool_call 拆成可执行的东西；参数坏掉也照样回一条错误结果。"""
    call = call if isinstance(call, dict) else {}
    fn_spec = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = str(fn_spec.get("name") or "")
    raw_args = fn_spec.get("arguments")
    call_id = str(call.get("id") or f"call-{round_no}-{idx}")
    args, bad_args = {}, False
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args or "{}")
        except ValueError:
            bad_args = True
    elif isinstance(raw_args, dict):
        args = raw_args
    return {"name": name, "args": args, "call_id": call_id, "bad_args": bad_args}


def _invoke(item: Dict[str, Any], impls: Dict[str, Any]) -> Dict[str, Any]:
    """执行一条调用；四类失败都变成结果回给模型，不炸整轮（与串行版逐字一致）。"""
    name = item["name"]
    if item["bad_args"]:
        return {"error": "bad_arguments", "detail": "arguments 不是合法 JSON"}
    if name not in impls or not callable(impls.get(name)):
        return {"error": "unknown_tool", "name": name, "available": sorted(impls)}
    try:
        return impls[name](item["args"] or {})
    except Exception as e:  # noqa: BLE001 - 工具自己炸了也只回错误
        return {"error": f"{type(e).__name__}: {e}"}


def _exec_calls(calls: List[Any], impls: Dict[str, Any], round_no: int,
                p: Dict[str, Any]) -> Dict[str, Any]:
    """**map-reduce 的 map 段**：同轮多条工具调用只读并发、写调用保序串行。

    为什么不是简单 `for`：模型（1214 起）一次就回好几条 tool_call，串行执行等于
    把模型侧的并行白扔掉。这里并发的是“执行”，回填给模型的 `tool` 消息仍按原始
    下标顺序——所以开关打开只改墙钟时间，上下文与串行版逐字相同。

    返回 `{"items": [...按原下标...], "parallel": 是否真的并发过}`。
    """
    plan = _parallel_plan(p)
    items = [_split_call(c, i, round_no) for i, c in enumerate(calls)]
    for it in items:
        it["parallel"] = False
    pool_idx: List[int] = []
    if plan["workers"] > 1:
        for i, it in enumerate(items):
            if it["name"] in plan["write"]:
                continue
            if plan["readonly"] is not None:
                if it["name"] in plan["readonly"]:
                    pool_idx.append(i)
                continue
            if plan["only_readonly"] and \
                    not it["name"].lower().startswith(_READONLY_PREFIXES):
                continue
            pool_idx.append(i)
    if len(pool_idx) > 1:
        with ThreadPoolExecutor(max_workers=min(plan["workers"], len(pool_idx))) as pool:
            futs = {pool.submit(_invoke, items[i], impls): i for i in pool_idx}
            for fut in as_completed(futs):
                i = futs[fut]
                try:
                    items[i]["outcome"] = fut.result()
                except Exception as e:  # noqa: BLE001 - 线程池自身报错也降级
                    items[i]["outcome"] = {"error": f"{type(e).__name__}: {e}"}
                items[i]["parallel"] = True
        for it in items:
            if "outcome" not in it:
                it["outcome"] = _invoke(it, impls)
    else:
        for it in items:
            it["outcome"] = _invoke(it, impls)
    return {"items": items, "parallel": any(it["parallel"] for it in items)}


def _fail(reason: str, backend: str = "",
          prompt_truncated: bool = False,
          tool_trace: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {"ok": False, "text": "", "chars": 0, "est_tokens": 0,
            "backend": backend, "model": "", "truncated": bool(prompt_truncated),
            "prompt_truncated": bool(prompt_truncated), "output_truncated": False,
            "degraded": True, "reason": reason,
            "tool_rounds": 0, "tool_trace": list(tool_trace or [])}


def _short(data: Any, limit: int = 200) -> str:
    try:
        s = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
    except Exception:  # noqa: BLE001
        s = ""
    return s[:limit]


def run_action(action: str, params: Optional[Dict[str, Any]] = None,
               ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if action == "chat":
        return chat(params, ctx)
    raise ValueError(f"llm 不支持的动作：{action}")


def register(runtime: Any, capability: str = "llm",
             actions: tuple = LLM_ACTIONS) -> None:
    """把 `llm/chat` 挂到一个 Agent 上。"""
    for action in actions:
        runtime.add_handler(capability, action,
                            (lambda a: (lambda p, c: run_action(a, p, c)))(action))
