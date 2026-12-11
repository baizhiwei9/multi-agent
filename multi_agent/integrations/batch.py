# -*- coding: utf-8 -*-
"""批量工具（框架级通用）：**一次调用收整批**，给任何挂在 multi-agent 上的项目用。

为什么放在框架里
----------------
框架侧是 LLM 选工具，而工具调用是逐条执行的（``integrations/llm.py`` 里
``for call in calls``），一轮只处理一个动作。让模型「一家公司一次」「一条序列一次」
地调，既烧 tool 轮次（``max_rounds`` 很快用尽），也拿不到并发。

所以框架提供两个**批量动作**：参数是列表，一次返回整批；并把「传列表、不要循环
单条」写进 :data:`TOOL_SPECS` 的函数描述——模型看到描述才会批量调。

放在框架层而不是某个项目里：任何项目（平衡表 / 股债 / 产业链 / 第三方的）
都能 ``register(runtime)`` 直接挂上，不需要各自抄一份。

两个动作
--------
| 动作 | 内部调用 | 参数 |
|---|---|---|
| ``data.collect`` | DataHub 私有桥 ``data_hub.core.private_edb.collect_refresh``（组间并发、组内串行）；导入不到退回 CLI ``python -m <私有包>.edb collect --codes ... --json`` | ``{"codes": [...]}`` |
| ``search.batch`` | 检索批量协议：stdin 收 ``{"mode":"batch","queries":[...]}``，stdout 回 ``{"hits":[...]}``；命令由 ``cmd`` 或 ``SEARCH_BATCH_CMD`` 给 | ``{"queries": [...]}`` |

用法（三行挂上）
----------------
```python
from multi_agent.integrations.batch import TOOL_SPECS, dispatch, register

register(runtime)                     # 挂 data/collect、search/batch
tools = TOOL_SPECS                    # 传给 llm.chat(tools=...)
# tool_caller=dispatch                # 模型调 data.collect 时一次吃整批
```

也可以直接调：

```python
dispatch("data.collect", {"codes": ["CN.RRR", "CN.M0"]})
dispatch("search.batch", {"queries": [{"query": "A 公司 丝杠 份额"}]})
```

边界
----
本层只做「批量入口 + 描述」，不做口径修正：数字仍以 DataHub 为准；检索命中只是
候选，进报告要带 ``url`` + ``query``，数字仍需一手来源核对。DataHub / 检索命令
没配置时返回结构化错误（``ok=False`` + ``error``），不静默返回空。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

__all__ = ["TOOL_SPECS", "collect", "search", "dispatch", "register", "attach"]

#: DataHub 根目录（找不到数据包时用它定位）
DATAHUB_ROOT_ENV = "DATAHUB_ROOT"
#: 检索批量命令的环境变量（等价于 ``--search-cmd``）
SEARCH_BATCH_ENV = "SEARCH_BATCH_CMD"


# ============================================================
# 给模型看的函数描述
# ============================================================

TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "data.collect",
            "description": (
                "批量刷新 EDB 宏观序列。**一次传一个 codes 列表，一次返回整批结果**；"
                "不要把同样的动作按单条序列循环调用。内部按数据源分组并发（组间并发、"
                "组内串行），失败会在 failed 里逐条标出，不需要整批重试。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "codes": {
                        "type": "array", "items": {"type": "string"},
                        "description": "series_id 列表，如 [\"CN.RRR\", \"CN.M0\"]；一次给全",
                    },
                    "concurrency": {"type": "integer", "description": "组间并发上限，默认 6"},
                    "timeout": {"type": "number", "description": "单条超时秒数；不传用采集层默认值"},
                    "retries": {"type": "integer", "description": "失败重试次数，默认 3"},
                },
                "required": ["codes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search.batch",
            "description": (
                "批量检索公开事实（份额 / CR5 / 定点进度等库里没有的长尾信息）。"
                "**一次传一个 queries 列表，一次返回整批命中**；不要一家公司一次地调。"
                "命中只是候选，进报告要带 url 与 query，数字仍需一手来源核对。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "node": {"type": "string"},
                                "companies": {"type": "array", "items": {"type": "string"}},
                                "query": {"type": "string"},
                            },
                        },
                        "description": "整批查询，一次给全",
                    },
                },
                "required": ["queries"],
            },
        },
    },
]


# ============================================================
# DataHub 批量取数
# ============================================================

def _datahub_root() -> Optional[Path]:
    """找 DataHub 根目录：``DATAHUB_ROOT`` → 框架同级 → 家目录。"""
    env = os.environ.get(DATAHUB_ROOT_ENV, "").strip()
    if env:
        path = Path(os.path.expanduser(env))
        if (path / "data_hub").is_dir():
            return path
    here = Path(__file__).resolve()
    for parent in here.parents:
        for name in ("datahub-multi-tier", "datahub"):
            cand = parent / name
            if (cand / "data_hub").is_dir():
                return cand
    for name in ("datahub-multi-tier", "datahub"):
        cand = Path.home() / name
        if (cand / "data_hub").is_dir():
            return cand
    return None


def _import_refresh():
    """经 data_hub 私有桥导入 EDB 采集入口；导入不到返回 ``None``（走 CLI）。"""
    root = _datahub_root()
    if root and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from data_hub.core.private_edb import collect_refresh
        return collect_refresh
    except Exception:  # noqa: BLE001 — 数据包不在本机就退回 CLI
        return None


def _dedupe(codes: Iterable[str]) -> List[str]:
    seen = set()
    out = []
    for code in codes or []:
        text = str(code).strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _normalize(result: Dict[str, Any], codes: List[str]) -> Dict[str, Any]:
    """采集层结果 → 模型好读的形状：``ok`` 是列表，``failed`` 是 code→错误文本。"""
    ok_map = dict(result.get("ok") or {})
    failed: Dict[str, str] = {}
    for key, value in dict(result.get("failed") or {}).items():
        if isinstance(value, dict):
            failed[str(key)] = str(value.get("error") or "未知错误")
        else:
            failed[str(key)] = str(value)
    elapsed_ms = result.get("elapsed_ms")
    elapsed_s = round(float(elapsed_ms) / 1000.0, 3) if elapsed_ms is not None else \
        round(float(result.get("elapsed_s") or 0.0), 3)
    return {
        "requested": len(codes),
        "ok": [code for code in codes if code in ok_map],
        "failed": failed,
        "skipped": {str(k): str(v) for k, v in (result.get("skipped") or {}).items()},
        "elapsed_s": elapsed_s,
        "groups": dict(result.get("groups") or {}),
        "complete": True,
    }


def _collect_via_cli(codes: List[str], concurrency: int, timeout: Optional[float],
                     retries: int) -> Dict[str, Any]:
    """退回 CLI：一次调用带全部 codes，stdout 最后一行是契约 JSON。"""
    root = _datahub_root()
    if root is None:
        return {"requested": len(codes), "ok": [],
                "failed": {c: f"找不到 DataHub：请设置 {DATAHUB_ROOT_ENV}" for c in codes},
                "skipped": {}, "elapsed_s": 0.0, "groups": {}, "complete": True,
                "error": f"找不到 DataHub：请设置 {DATAHUB_ROOT_ENV} 或安装 data_hub"}
    try:
        from data_hub.core.private_edb import PKG as _AK_PKG
    except Exception as exc:  # noqa: BLE001 - 旧版 data_hub 没有 PKG/私有桥
        return {"requested": len(codes), "ok": [],
                "failed": {c: "DataHub 私有桥不可用，需升级 datahub-multi-tier" for c in codes},
                "skipped": {}, "elapsed_s": 0.0, "groups": {}, "complete": False,
                "error": ("data_hub.core.private_edb 不可用"
                          f"（{type(exc).__name__}: {str(exc)[:160]}）；"
                          "请升级 datahub-multi-tier 到含 PKG/collect_refresh 的版本")}
    cmd = [sys.executable, "-m", _AK_PKG + ".edb", "collect",
           "--codes", ",".join(codes), "--json",
           "--concurrency", str(concurrency), "--retries", str(retries)]
    if timeout:
        cmd += ["--timeout", str(timeout)]
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                          timeout=600)  # noqa: S603 - 固定命令
    lines = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
    if not lines:
        return {"requested": len(codes), "ok": [],
                "failed": {c: "采集命令无输出" for c in codes}, "skipped": {},
                "elapsed_s": 0.0, "groups": {}, "complete": True,
                "error": (proc.stderr or "")[:300]}
    try:
        return _normalize(json.loads(lines[-1]), codes)
    except ValueError:
        return {"requested": len(codes), "ok": [],
                "failed": {c: "采集输出不是 JSON" for c in codes}, "skipped": {},
                "elapsed_s": 0.0, "groups": {}, "complete": True,
                "error": lines[-1][:300]}


def collect(codes: Iterable[str], concurrency: int = 6,
            timeout: Optional[float] = None, retries: int = 3) -> Dict[str, Any]:
    """一次刷新整批 EDB 序列（组间并发、组内串行）。

    Args:
        codes: series_id 列表（去重、忽略空串）；**一次给全**，不要逐条调。
        concurrency: 组间并发上限，默认 6。
        timeout: 单条超时秒数；``None`` 用采集层默认值。
        retries: 失败重试次数，默认 3。

    Returns:
        dict: ``{"requested", "ok": [code...], "failed": {code: 错误文本},
        "skipped", "elapsed_s", "groups", "complete"}``。
    """
    wanted = _dedupe(codes)
    if not wanted:
        return {"requested": 0, "ok": [], "failed": {}, "skipped": {},
                "elapsed_s": 0.0, "groups": {}, "complete": True}

    refresh = _import_refresh()
    if refresh is not None:
        try:
            result = refresh(wanted, concurrency=concurrency, timeout=timeout, retries=retries)
        except TypeError:            # 旧签名没有 timeout/retries
            result = refresh(wanted, concurrency=concurrency)
        return _normalize(result or {}, wanted)
    return _collect_via_cli(wanted, concurrency, timeout, retries)


# ============================================================
# 检索批量（一次命令收整批）
# ============================================================

def _run_search_cmd(cmd: str, queries: List[Dict[str, Any]], timeout: int = 180) -> List[Dict[str, Any]]:
    """批量检索协议：stdin 收整批、stdout 回整批（框架不绑定具体检索实现）。"""
    payload = json.dumps({"mode": "batch", "queries": queries}, ensure_ascii=False)
    proc = subprocess.run(cmd, shell=True, input=payload, capture_output=True,
                          text=True, timeout=timeout)          # noqa: S602 - 命令由使用方显式给
    if proc.returncode != 0:
        raise RuntimeError(f"检索命令退出码 {proc.returncode}: {(proc.stderr or '')[:200]}")
    raw = (proc.stdout or "").strip()
    data = json.loads(raw) if raw else {}
    hits = data.get("hits") if isinstance(data, dict) else data
    if not isinstance(hits, list):
        raise RuntimeError(f"检索输出缺少 hits 列表: {raw[:200]}")
    return hits


def search(queries: List[Dict[str, Any]],
           cmd: Optional[str] = None, timeout: int = 180) -> Dict[str, Any]:
    """一次检索整批查询（批量协议，不逐条调）。

    Args:
        queries: 整批查询，每项至少含 ``query``；建议带 ``id`` / ``node`` / ``companies``。
        cmd: 检索命令；不传则读环境变量 ``SEARCH_BATCH_CMD``。
        timeout: 整批超时秒数。

    Returns:
        dict: ``{"ok": True, "hits": [...], "queries": N}``；未配置命令时
        ``{"ok": False, "error": ...}``，不静默返回空。
    """
    batch_cmd = (cmd or os.environ.get(SEARCH_BATCH_ENV, "")).strip()
    if not batch_cmd:
        return {"ok": False, "hits": [], "queries": 0,
                "error": f"未配置检索批量命令：请传 cmd 或设置 {SEARCH_BATCH_ENV}"}
    if not queries:
        return {"ok": True, "hits": [], "queries": 0}
    try:
        hits = _run_search_cmd(batch_cmd, list(queries), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — 检索失败按降级返回
        return {"ok": False, "hits": [], "queries": len(queries),
                "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "hits": list(hits or []), "queries": len(queries)}


# ============================================================
# 挂到任意 runtime
# ============================================================

def dispatch(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """按工具名分发（可直接当 ``llm.chat(..., tool_caller=dispatch)``）。

    Args:
        name: ``data.collect`` / ``search.batch``。
        args: 模型给的参数（已是 dict）。

    Returns:
        dict: 与 :func:`collect` / :func:`search` 同结构；参数不对或工具名未知时
        ``{"ok": False, "error": ...}``。
    """
    payload = dict(args or {})
    if name == "data.collect":
        codes = payload.pop("codes", None)
        if not isinstance(codes, (list, tuple)):
            return {"ok": False, "error": "codes 必须是列表（一次给全，不要逐条调）"}
        return collect(codes, **{k: payload[k] for k in ("concurrency", "timeout", "retries")
                                 if k in payload})
    if name == "search.batch":
        queries = payload.pop("queries", None)
        if not isinstance(queries, (list, tuple)):
            return {"ok": False, "error": "queries 必须是列表（一次给全）"}
        return search(list(queries), **{k: payload[k] for k in ("cmd", "timeout")
                                        if k in payload})
    return {"ok": False, "error": f"未知批量工具: {name}"}


def register(runtime: Any) -> None:
    """把批量动作挂到 runtime（``runtime.add_handler(capability, action, fn)``）。

    任何项目都能调：挂完模型看到 ``data/collect`` 与 ``search/batch``，配合
    :data:`TOOL_SPECS` 的描述会一次传列表，而不是循环单条。
    """
    runtime.add_handler("data", "collect",
                        lambda p, c=None: dispatch("data.collect", p or {}))
    runtime.add_handler("search", "batch",
                        lambda p, c=None: dispatch("search.batch", p or {}))


#: ``register`` 的别名（语义更直白：把批量能力附到某个 agent / project 上）
attach = register