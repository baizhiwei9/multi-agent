"""DataHub 只读取数接入（capability = `datahub`）。

为什么单独一个适配器
====================
DataHub 已经把「宏观 EDB + 微观行情」收敛成对外两个动作（`datahub/api.py`：
catalog / query）。这里只做三件事：找到那个文件、进程内加载、把它挂到 Hub 上。
**不复制取数逻辑，不碰 DataHub 的库和缓存目录**——职责边界和 `data_feed.py` 一样。

为什么只注册三个动作
====================
Hub 的 MCP 暴露是按 `capability × action` 展开成工具的，动作越多每轮上下文越贵。
所以这里刻意压到三个：

| 动作 | 作用 | 典型调用 |
| --- | --- | --- |
| `catalog` | 有什么：数据集清单 + 宏观序列数 / 微观标的数 | 角色开工前探一次 |
| `query` | 统一取数：dataset + 参数 | 已知 dataset 时精确取 |
| `series` | 便捷取数：给 code / name 直接取最近 N 条 | 审计最常用的一条路 |

`series` 会在宏观序列与微观行情之间按顺序探测，返回里带 `scope` 说明命中的是哪一侧，
不会把「宏观查不到」当成「数据为 0」。

配置
====
路径解析顺序（找到第一个存在的 `api.py`）：

1. `DATAHUB_API`：直接给 `api.py` 的绝对路径（推荐，跨机器部署时明确指定）
2. `DATAHUB_ROOT`：DataHub 根目录，取 `<root>/api.py`
3. 内置候选：`<workspace>/datahub/api.py`、`<multi-agent>/../datahub/api.py`

用法
====
```python
from multi_agent.integrations.datahub_gateway import register

register(runtime)                       # 动作：datahub/catalog、datahub/query、datahub/series
register(runtime, capability="macro")   # 也可以换个能力名，给不同角色分不同权限
```
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

ACTIONS = ("catalog", "query", "series")
CAPABILITY = "datahub"

#: 进程内缓存已加载的 api 模块，避免每次调用重新解析路径
_API_LOCK = threading.Lock()
_API_CACHE: Dict[str, Any] = {}


def _candidates() -> List[Path]:
    out: List[Path] = []
    env_api = os.environ.get("DATAHUB_API")
    if env_api:
        out.append(Path(env_api))
    env_root = os.environ.get("DATAHUB_ROOT")
    if env_root:
        out.append(Path(env_root) / "api.py")
    here = Path(__file__).resolve()
    # multi_agent/integrations/datahub_gateway.py → 上溯到 multi-agent 根
    repo = here.parents[2]
    out.append(repo / ".." / "datahub" / "api.py")
    out.append(repo.parent / "datahub" / "api.py")
    return out


def api_path() -> Optional[Path]:
    for p in _candidates():
        try:
            p = p.resolve()
        except OSError:
            continue
        if p.exists():
            return p
    return None


def load_api():
    """进程内加载 DataHub 的 api.py；找不到就抛 RuntimeError（不静默降级）。"""
    path = api_path()
    if path is None:
        tried = ", ".join(str(p) for p in _candidates())
        raise RuntimeError(
            "找不到 DataHub api.py；请设置 DATAHUB_API 或 DATAHUB_ROOT。已试："
            f"{tried}")
    key = str(path)
    with _API_LOCK:
        if key in _API_CACHE:
            return _API_CACHE[key]
        spec = importlib.util.spec_from_file_location("datahub_api", key)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载 {key}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("datahub_api", mod)
        spec.loader.exec_module(mod)
        _API_CACHE[key] = mod
        return mod


# ───────────────────────────────────────────── 动作
def catalog(params: Dict[str, Any]) -> Dict[str, Any]:
    p = params or {}
    api = load_api()
    return api.catalog(domain=p.get("domain"), q=p.get("q"))


def query(params: Dict[str, Any]) -> Dict[str, Any]:
    p = dict(params or {})
    dataset = p.pop("dataset", None)
    if not dataset:
        api = load_api()
        return {"ok": False, "error": "missing_params", "need": ["dataset"],
                "available": sorted(api.DATASETS),
                "hint": "dataset 从 catalog 动作取，如 macro.series / micro.index"}
    api = load_api()
    return api.query(dataset, **p)


def series(params: Dict[str, Any]) -> Dict[str, Any]:
    """给 code/name 直接取最近 N 条：先按宏观序列查，再退微观指数、个股、概念。

    返回里带 `scope`（macro / micro.index / micro.stock / micro.concept），
    调用方据此知道这个数来自哪一侧；四处都没有时返回 ok=false 并列出试过的 scope。
    """
    p = dict(params or {})
    key = p.get("code") or p.get("name")
    tail = p.get("tail") or 24
    if not key:
        return {"ok": False, "error": "missing_params", "need": ["code 或 name"],
                "hint": "宏观序列代码用 catalog/series_list 查，如 PPI_YOY；指数如 801010"}
    scope = p.get("scope")
    api = load_api()
    tries: List[str]
    if scope == "macro":
        tries = ["macro.series"]
    elif scope == "micro":
        tries = ["micro.index", "micro.stock", "micro.concept"]
    else:
        tries = ["macro.series", "micro.index", "micro.stock", "micro.concept"]

    attempted: List[str] = []
    for ds in tries:
        attempted.append(ds)
        if ds == "macro.series":
            res = api.query(ds, code=key, start=p.get("start"), end=p.get("end"), tail=tail)
        elif ds == "micro.concept":
            res = api.query(ds, name=key, start=p.get("start"), end=p.get("end"), tail=tail)
        else:
            res = api.query(ds, code=key, start=p.get("start"), end=p.get("end"), tail=tail)
        if res.get("ok") and res.get("rows"):
            res["scope"] = ds
            res["action"] = "series"
            return res
    return {"ok": False, "error": "no_data", "key": key, "attempted": attempted,
            "rows": [], "hint": "四个 scope 都没命中；先用 catalog 看有什么，缺数不等于 0"}


def run_action(action: str, params: Dict[str, Any],
               ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    try:
        if action == "catalog":
            return catalog(params)
        if action == "query":
            return query(params)
        if action == "series":
            return series(params)
        raise ValueError(f"datahub 不支持的动作：{action}")
    except Exception as e:  # 取数失败不打断编排，如实回错误
        return {"ok": False, "error": "gateway_error", "action": action,
                "detail": f"{type(e).__name__}: {e}"}


def register(runtime, capability: str = CAPABILITY) -> None:
    """把一个 Agent 注册成 DataHub 取数角色。

    ```python
    from multi_agent.integrations.datahub_gateway import register
    register(runtime)     # 动作：datahub/catalog、datahub/query、datahub/series
    ```
    """
    for action in ACTIONS:
        runtime.add_handler(capability, action, lambda p, c, a=action: run_action(a, p, c))