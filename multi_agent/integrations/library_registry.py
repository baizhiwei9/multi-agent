"""统一库注册：一个 YAML 一个库，一个 `register_all()` 挂全部。

为什么不再一库一个适配器
========================
`datahub_gateway.py` 那种写法每接一个库就多 2–3 个工具定义，库一多，上下文和
prompt 缓存都会被拖垮。这里把"库"变成配置：

    config/libraries/<name>.yaml  →  register_all(runtime)  →  能力 `lib`，动作 catalog/query

**无论接多少个库，永远只有两个工具定义**：`lib__catalog`、`lib__query`。
库名是 `query` 的一个参数，不是工具名。

入口不强制叫 `api.py`
======================
每个库的入口在 YAML 里用 `entry` 指明，三种 `kind`：

| kind | entry | 要求 |
| --- | --- | --- |
| `python` | .py 文件路径（相对仓库根或绝对），可给多条按序探测 | 模块里有 `catalog(**kw)` 与 `query(dataset, **kw)`（或 `run_action`） |
| `cmd` | 命令模板，如 `python /opt/x/cli.py {action}` | params 走 stdin（JSON），stdout 回一行 JSON |
| `http` | 服务地址，如 `http://127.0.0.1:8800/lib` | POST `<entry>/<action>`，body 为 params JSON |

所以"必须有个 api.py"不成立：文件叫什么、在哪个目录、是不是 Python，都由 YAML 决定。

YAML 字段
=========
    name: datahub                 # 库名 = query 的 library 参数
    title: DataHub 采集库          # 一句话说明，catalog 里回给模型
    kind: python                  # python | cmd | http
    entry:                        # 标量或列表；列表按序探测第一个存在的
      - ${DATAHUB_API}
      - ../../datahub/api.py
    actions: [catalog, query]     # 可选，默认就这两个；多写会被忽略（只读层不开放写）

配置错误在 `register_all()` 里就抛出来（启动即失败），不拖到第一次查询。
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_DIR = REPO_ROOT / "config" / "libraries"

#: 覆盖配置目录：不设则用仓库内 `config/libraries`
ENV_CONFIG_DIR = "MULTI_AGENT_LIB_CONFIG"

LOG = logging.getLogger(__name__)

CAPABILITY = "lib"
ACTIONS = ("catalog", "query")

_LOAD_LOCK = threading.Lock()
_MODULE_CACHE: Dict[str, Any] = {}


# ───────────────────────────────────────────── YAML
def _strip_comment(line: str) -> str:
    out, quote = [], None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            continue
        if ch == "#" and (not out or out[-1] in " \t"):
            break
        out.append(ch)
    return "".join(out)


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _expand_env(v: str) -> str:
    """展开 ``${VAR}`` / ``$VAR``；**未设置的变量展开为空串**（README 承诺的行为）。

    ``os.path.expandvars`` 会原样保留 ``${UNSET}``，导致 ``entry`` 里出现一个
    看起来像路径的字符串，``resolve()`` 白试一遍；空串则被 load_specs 过滤掉。
    """
    return _ENV_RE.sub(lambda m: os.environ.get(m.group(1) or m.group(2), ""), v)


def _scalar(v: str) -> Any:
    v = v.strip()
    if v[:1] in "\"'" and v[-1:] == v[:1] and len(v) >= 2:
        return v[1:-1]
    low = v.lower()
    if low in ("", "~", "null", "none"):
        return None
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    if v.startswith("[") and v.endswith("]"):
        return [_scalar(x) for x in v[1:-1].split(",") if x.strip()]
    return _expand_env(v)


def mini_yaml(text: str) -> Dict[str, Any]:
    """极简 YAML：顶层标量 + 一级列表 + 列表项里的扁平 map。

    仅在没有 PyYAML 时兜底（本仓 dependencies 为空，CI 不保证装 yaml）。
    """
    root: Dict[str, Any] = {}
    cur_key: Optional[str] = None
    cur_item: Optional[Dict[str, Any]] = None
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if indent == 0:
            cur_item = None
            if body.endswith(":"):
                cur_key = body[:-1].strip()
                root[cur_key] = []
            else:
                k, _, v = body.partition(":")
                root[k.strip()] = _scalar(v)
                cur_key = None
            continue
        if cur_key is None:
            continue
        if body.startswith("- "):
            item = body[2:].strip()
            # 列表项里的扁平 map（``- name: x``）才拆键值；``http://…`` 这类带
            # 冒号的入口是**标量**，按 map 拆会变成 {"http": "//127.0.0.1:8800/lib"}
            k = item.partition(":")[0].strip() if ":" in item else ""
            is_map = (bool(k) and item[:1] not in "\"'"
                      and not _URI_RE.match(item)
                      and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\-]*", k) is not None)
            if is_map:
                _, _, v = item.partition(":")
                cur_item = {k: _scalar(v)}
                root[cur_key].append(cur_item)
            else:
                root[cur_key].append(_scalar(item))
                cur_item = None
        elif ":" in body and isinstance(cur_item, dict):
            k, _, v = body.partition(":")
            cur_item[k.strip()] = _scalar(v)
    return root


def _expand_deep(obj: Any) -> Any:
    """递归展开字符串里的 ``${VAR}``：mini_yaml 与 PyYAML 两条路径行为一致。"""
    if isinstance(obj, str):
        return _expand_env(obj)
    if isinstance(obj, list):
        return [_expand_deep(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand_deep(v) for k, v in obj.items()}
    return obj


def load_yaml(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text)
        # PyYAML 不会展开 ``${VAR}``（mini_yaml 里由 _scalar 完成）；
        # 两条路径必须同一套语义，否则“装了 PyYAML 的机器”会静默失效。
        return _expand_deep(data or {})
    except ImportError:
        return mini_yaml(text)


# ───────────────────────────────────────────── 规格
@dataclass
class LibrarySpec:
    name: str
    title: str
    kind: str
    entries: List[str] = field(default_factory=list)
    action_list: List[str] = field(default_factory=lambda: list(ACTIONS))
    source: str = ""

    def resolve(self) -> Optional[Path]:
        """python kind：按 entry 顺序找第一个存在的文件。"""
        for raw in self.entries:
            if not raw:
                continue
            p = Path(os.path.expanduser(str(raw)))
            if not p.is_absolute():
                p = (REPO_ROOT / p).resolve()
            if p.is_file():
                return p
        return None


def load_specs(config_dir: Optional[str] = None,
               skip_unresolved: bool = False) -> Dict[str, LibrarySpec]:
    """读目录下所有 YAML。

    ``skip_unresolved=True``：python 库的 entry 一个都不存在时**跳过这个库**
    （用于"可选外部仓库"，如 DataHub 不一定装在同一台机器）；
    默认 ``False`` 时抛 ``FileNotFoundError``（启动即失败）。
    其它配置错误（kind 拼错、entry 缺字段）两种情况都抛。
    """
    d = Path(config_dir).resolve() if config_dir else DEFAULT_CONFIG_DIR
    if not d.exists():
        raise FileNotFoundError(f"库配置目录不存在：{d}")
    specs: Dict[str, LibrarySpec] = {}
    for fp in sorted(d.glob("*.yaml")) + sorted(d.glob("*.yml")):
        cfg = load_yaml(fp)
        name = str(cfg.get("name") or fp.stem).strip()
        kind = str(cfg.get("kind") or "python").strip().lower()
        if kind not in ("python", "cmd", "http"):
            raise ValueError(f"{fp.name}: kind 只能是 python/cmd/http，收到 {kind}")
        entry = cfg.get("entry")
        entries = entry if isinstance(entry, list) else [entry]
        entries = [str(e) for e in entries if e not in (None, "")]
        if not entries:
            raise ValueError(f"{fp.name}: 缺少 entry")
        spec = LibrarySpec(name=name, title=str(cfg.get("title") or name), kind=kind,
                           entries=entries, source=fp.name)
        if kind == "python" and spec.resolve() is None:
            if skip_unresolved:
                LOG.info("跳过库 %s：python entry 都不存在 %s", name, entries)
                continue
            raise FileNotFoundError(
                f"{fp.name}: python 库 {name} 的 entry 一个都不存在：{entries}")
        specs[name] = spec
    return specs


# ───────────────────────────────────────────── 调用
def _load_module(spec: LibrarySpec):
    path = spec.resolve()
    if path is None:
        raise FileNotFoundError(f"库 {spec.name} 无可用入口：{spec.entries}")
    key = str(path)
    with _LOAD_LOCK:
        if key in _MODULE_CACHE:
            return _MODULE_CACHE[key]
        mod_name = f"_lib_{re.sub(r'[^0-9A-Za-z_]', '_', spec.name)}"
        mspec = importlib.util.spec_from_file_location(mod_name, key)
        if mspec is None or mspec.loader is None:
            raise RuntimeError(f"无法加载 {key}")
        mod = importlib.util.module_from_spec(mspec)
        sys.modules.setdefault(mod_name, mod)
        mspec.loader.exec_module(mod)
        _MODULE_CACHE[key] = mod
        return mod


def _call_python(spec: LibrarySpec, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    mod = _load_module(spec)
    if action == "catalog":
        fn = getattr(mod, "catalog", None)
        if fn is None:
            raise AttributeError(f"{spec.name}: 缺少 catalog()")
        return fn(**(params or {}))
    fn = getattr(mod, "query", None)
    if fn is not None:
        p = dict(params or {})
        dataset = p.pop("dataset", None)
        if not dataset:
            return {"ok": False, "error": "missing_params", "need": ["dataset"],
                    "hint": f"{spec.name} 的 dataset 见 catalog"}
        return fn(dataset, **p)
    ra = getattr(mod, "run_action", None)
    if ra is None:
        raise AttributeError(f"{spec.name}: 缺少 query() 或 run_action()")
    return ra(action, params or {}, None)


def _call_cmd(spec: LibrarySpec, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    tpl = spec.entries[0].replace("{action}", action)
    argv = shlex.split(tpl)
    if not argv:
        raise ValueError(f"{spec.name}: cmd entry 为空")
    payload = json.dumps(params or {}, ensure_ascii=False)
    proc = subprocess.run(argv, input=payload, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        return {"ok": False, "error": "cmd_failed", "detail": (proc.stderr or "")[-400:]}
    line = (proc.stdout or "").strip().splitlines()
    if not line:
        return {"ok": False, "error": "cmd_empty", "detail": "stdout 为空"}
    return json.loads(line[-1])


def _call_http(spec: LibrarySpec, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    url = spec.entries[0].rstrip("/") + "/" + action
    data = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 配置即信任边界
        return json.loads(r.read().decode("utf-8"))


def call(spec: LibrarySpec, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    if spec.kind == "python":
        return _call_python(spec, action, params)
    if spec.kind == "cmd":
        return _call_cmd(spec, action, params)
    return _call_http(spec, action, params)


# ───────────────────────────────────────────── 动作
def catalog(library: Optional[str] = None, q: Optional[str] = None,
            config_dir: Optional[str] = None) -> Dict[str, Any]:
    specs = load_specs(config_dir, skip_unresolved=True)
    rows: List[Dict[str, Any]] = []
    for name, spec in specs.items():
        if library and name != library:
            continue
        try:
            res = call(spec, "catalog", {}) or {}
            for d in res.get("datasets") or []:
                item = {"library": name, "dataset": d.get("name"),
                        "title": d.get("title"), "params": d.get("params")}
                if d.get("available") is not None:
                    item["available"] = d["available"]
                if q and q.lower() not in str(item["dataset"]).lower() \
                        and q not in str(item["title"] or ""):
                    continue
                rows.append(item)
        except Exception as e:  # 单个库挂掉不拖累其它库
            rows.append({"library": name, "error": f"{type(e).__name__}: {e}"})
    return {"ok": True, "n": len(rows), "libraries": sorted(specs),
            "datasets": rows,
            "hint": "取数：query(library, dataset, ...)；库名不是工具名"}


def query(library: str = "", dataset: str = "", config_dir: Optional[str] = None,
          **params: Any) -> Dict[str, Any]:
    specs = load_specs(config_dir, skip_unresolved=True)
    spec = specs.get(library)
    if spec is None:
        return {"ok": False, "error": "unknown_library", "library": library,
                "available": sorted(specs)}
    if not dataset:
        return {"ok": False, "error": "missing_params", "need": ["dataset"],
                "hint": f"先 catalog(library='{library}')"}
    try:
        res = call(spec, "query", {"dataset": dataset, **params})
    except Exception as e:
        return {"ok": False, "library": library, "dataset": dataset,
                "error": "library_error", "detail": f"{type(e).__name__}: {e}"}
    if isinstance(res, dict):
        res.setdefault("library", library)
    return res


def libraries(config_dir: Optional[str] = None) -> Dict[str, Any]:
    # 列清单是诊断用途：可选库（如 DataHub）没装时不应把 CLI 弄崩
    specs = load_specs(config_dir, skip_unresolved=True)
    return {"ok": True, "n": len(specs),
            "libraries": [{"name": s.name, "title": s.title, "kind": s.kind,
                           "actions": s.action_list, "config": s.source}
                          for s in specs.values()]}


def _safe(fn, params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return fn(**(params or {}))
    except Exception as e:
        return {"ok": False, "error": "registry_error", "detail": f"{type(e).__name__}: {e}"}


def register_all(runtime, config_dir: Optional[str] = None,
                 capability: str = CAPABILITY,
                 skip_unresolved: bool = False) -> Dict[str, str]:
    """把所有 YAML 声明的库挂成一个能力（默认 `lib`），只有 catalog/query 两个动作。

    配置有问题在这里就抛，做到"启动即失败"，而不是第一次查询才发现。

    ```python
    from multi_agent.integrations.library_registry import register_all
    register_all(runtime)                       # 读 config/libraries/*.yaml
    register_all(runtime, capability="lib2")    # 想分两套权限时换个能力名
    ```
    """
    specs = load_specs(config_dir, skip_unresolved=skip_unresolved)
    runtime.add_handler(capability, "catalog",
                        lambda p, c: _safe(lambda **kw: catalog(config_dir=config_dir, **kw), p))
    runtime.add_handler(capability, "query",
                        lambda p, c: _safe(lambda **kw: query(config_dir=config_dir, **kw), p))
    return {name: s.kind for name, s in specs.items()}


def register_if_configured(runtime, config_dir: Optional[str] = None,
                           capability: str = CAPABILITY) -> Dict[str, str]:
    """按需挂载：**没装就跳过，配置写错仍然抛错**。

    与 :func:`register_all` 的区别只有一处宽容度：python 库的 entry 一个都不
    存在时（如 DataHub 不在这台机器上）跳过这个库，其它库照挂；目录不存在或
    目录里没有 `*.yaml` 时返回空 dict，进程照常起。

    结构错误不受宽容：缺 `entry`、`kind` 拼错、YAML 语法坏 → 照样抛错，不让
    问题拖到第一次查询。

    目录解析顺序：显式 `config_dir` → 环境变量 `MULTI_AGENT_LIB_CONFIG`
    → 仓库内 `config/libraries`。
    """
    raw = config_dir or os.environ.get(ENV_CONFIG_DIR) or str(DEFAULT_CONFIG_DIR)
    d = Path(os.path.expanduser(raw)).resolve()
    if not d.is_dir():
        return {}
    if not (sorted(d.glob("*.yaml")) + sorted(d.glob("*.yml"))):
        return {}
    specs = load_specs(str(d), skip_unresolved=True)
    if not specs:
        return {}
    return register_all(runtime, config_dir=str(d), capability=capability,
                        skip_unresolved=True)
