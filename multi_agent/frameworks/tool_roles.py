"""工具席的模型开关：默认**只走搜索/规则/算法**，一个 token 都不烧。

panel 里的席位分两类：

    debate 席（分析师、辩手、经理、审计）   —— 靠模型论证，profile 决定用哪档
    tool 席（验证官、事件研究官、情景合成官）—— 靠规则、取数与算术出结论

tool 席的结论是**算出来的**，不是说服出来的：验证官把证伪条件排到财报日历上，
事件研究官算事件窗超额，情景合成官按概率加权。这些活模型插不上手，接上去只会
多烧 token、多一层编数字的风险。所以开关缺省是关的，且**写死在配置里**（
`config/detective_panel.json` 的 `tool_roles`），不是藏在某段代码里。

    {"tool_roles": {"verifier": {"path": "rule", "profile": "chat", "llm": false}}}

`llm: false`     → `maybe_chat()` 直接跳过，返回 `skipped=True`，调用方按规则路继续
`llm: true`      → 才调模型做一档增强（例如让模型把陈述句改写成可核对的形式）
未登记的角色     → 按 `DEFAULT_ROLE` 处理（关）。缺省关比缺省开安全：
                   忘配一个角色，不会悄悄产生账单。

「开」只认明确真值：`true` / `1` / `"yes"` / `"on"` / `"y"`（大小写与首尾空白不敏感）；
其余一律关，包括 `"false"` 字符串、`0`、空串、`None`。**这条归一化在 `role()` 里做**，
所以调用方直接传已解析的 `tool_roles` 段（不经过 `load()`）也照样生效。

`profile` 在开关关闭时**不产生任何调用**，只是「哪天要开，用哪档」的占位。

安装形态提醒：默认路径是仓库根的 `config/detective_panel.json`。`pip install`（非 `-e`）
不会把该文件装进包，`ROOT` 会变 site-packages，此时必须用 `PANEL_CONFIG` 指到部署的
panel 文件，否则读不到配置、一律按关处理（安全侧，但「配置里写了 llm:true」不会生效）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = ROOT / "config" / "detective_panel.json"

#: 未登记角色的兜底：只走规则路。`path` 说明这条结论是怎么来的（报告里要写清）。
DEFAULT_ROLE: Dict[str, Any] = {"profile": "chat", "llm": False, "path": "rule"}

#: 认作「开」的字面值。其它一律按关处理——配置里写 `"false"` 字符串也不能意外打开。
_TRUTHY = {"1", "true", "yes", "on", "y"}


def _as_bool(value: Any) -> bool:
    """把配置里的开关值收敛成布尔：只有明确的真值才算开。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return False


def load(path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """读 `tool_roles` 段：角色名 → {profile, llm, path}。

    配置缺失、坏 JSON、段缺失都返回空表（调用方按 `DEFAULT_ROLE` 走关），
    不抛异常——工具席是报告链路的一环，不能因为一个配置笔误把整篇报告干掉。
    """
    p = Path(path or os.environ.get("PANEL_CONFIG") or DEFAULT_PATH)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = cfg.get("tool_roles") if isinstance(cfg, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for name, row in raw.items():
        if str(name).startswith("_") or not isinstance(row, dict):
            continue
        out[str(name).strip()] = {
            "name": str(row.get("name") or name).strip(),
            "profile": str(row.get("profile") or DEFAULT_ROLE["profile"]).strip(),
            "llm": _as_bool(row.get("llm")),
            "path": str(row.get("path") or DEFAULT_ROLE["path"]).strip(),
        }
    return out


def role(name: str, cfg: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """单个角色的开关；未登记时返回兜底（关）。

    `cfg` 既可以是 `load()` 的产物，也可以直接是已解析的 `tool_roles` 段。这里会
    **再归一化一次** `llm`：否则调用方绕过 `load()` 传 `{"llm": "false"}` 时，字符串
    在 Python 里是真值，会把「关」误当成「开」——那正是本模块要防的烧 token。
    `registered` 区分「登记了但关」与「根本没登记」，便于报告写清原因。
    """
    table = load() if cfg is None else cfg
    key = str(name or "").strip()
    hit = table.get(key) if isinstance(table, dict) else None
    registered = isinstance(hit, dict)
    spec = {**DEFAULT_ROLE, **hit} if registered else {**DEFAULT_ROLE, "name": key}
    spec["name"] = str(spec.get("name") or key).strip()
    spec["llm"] = _as_bool(spec.get("llm"))
    spec["profile"] = str(spec.get("profile") or DEFAULT_ROLE["profile"]).strip()
    spec["path"] = str(spec.get("path") or DEFAULT_ROLE["path"]).strip()
    spec["registered"] = registered
    return spec


def llm_enabled(name: str,
                cfg: Optional[Dict[str, Dict[str, Any]]] = None) -> bool:
    """这个角色此刻会不会调模型。"""
    return bool(role(name, cfg).get("llm"))


def profile(name: str,
            cfg: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    """开关打开时用哪档（关着也返回，但不会产生调用）。"""
    return str(role(name, cfg).get("profile") or DEFAULT_ROLE["profile"])


def maybe_chat(name: str, system: str, prompt: str,
               chat_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
               cfg: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """按开关决定要不要问模型。

    - 关：返回 `{"skipped": True, "llm": False, "role", "path", "reason", ...}`，
      **不调用** `chat_fn`。调用方看到 `skipped` 就继续走规则路，别把空当失败。
    - 开：调 `chat_fn({"profile": ..., "system": ..., "prompt": ...})` 并把结果原样带回，
      另加 `"llm": True` / `"profile"` / `"role"` / `"path"` 便于记账。
    - 开着但模型调用抛错：**不往上抛**，返回 `ok=False, degraded=True, error=...`——
      工具席是报告链路的一环，不能因为一次模型调用失败把整篇报告干掉（与 `llm.chat`
      失败即 degraded 的约定一致）。

    返回结构在开关开/关两侧保持一致：`llm / profile / role / path` 始终存在。
    """
    spec = role(name, cfg)
    prof = str(spec.get("profile") or DEFAULT_ROLE["profile"])
    path = str(spec.get("path") or DEFAULT_ROLE["path"])
    key = str(spec.get("name") or name or "").strip()
    if not spec.get("llm"):
        if spec.get("registered"):
            reason = (f"{name} 的模型开关是关的（配置 tool_roles.{name}.llm=false），"
                      f"只走 {path} 路")
        else:
            reason = f"{name} 未在 tool_roles 里登记，按关处理，只走 {path} 路"
        return {"skipped": True, "llm": False, "profile": prof, "role": key,
                "path": path, "registered": bool(spec.get("registered")),
                "reason": reason}
    if chat_fn is None:
        from multi_agent.integrations import llm as _llm_layer  # 延迟导入：没配模型也能 import 本模块
        chat_fn = _llm_layer.chat
    try:
        out = chat_fn({"profile": prof, "system": system, "prompt": prompt})
    except Exception as exc:  # noqa: BLE001 - 模型调用失败按 degraded 回传，不炸报告链路
        return {"ok": False, "degraded": True, "llm": True, "profile": prof,
                "role": key, "path": path,
                "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(out, dict):
        return {"ok": False, "degraded": True, "llm": True, "profile": prof,
                "role": key, "path": path,
                "error": f"chat_fn 返回 {type(out).__name__}，不是 dict"}
    return {**out, "llm": True, "profile": prof, "role": key, "path": path}