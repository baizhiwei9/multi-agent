"""技能可执行层：每角色一个**独立执行上下文**（子进程 / cwd / env 白名单 / 配额）。

共享与隔离的边界
-------------
- **技能可共享**：SKILL.md 只读，同一份文件可被多个角色绑定；命令文本来自配置，运行期不改。
- **上下文必隔离**：每次执行起独立子进程；cwd 落在 `SKILL_CTX_ROOT/<role>/`；env 只给白名单
  （`PATH`/`PYTHONPATH`/编码/时区 + 配置显式允许的变量），**不继承 `LLM_TOKEN` 等密钥**；
  同一角色串行（复用 `kb_guard` 的角色锁），不同角色并行、互不共享变量与目录。
- **失败隔离**：超时 / 非 0 退出 / stdout 不是 JSON → 只有这个角色这次拿 `degraded`，
  写清原因，不影响别的角色、别的技能，也不阻断整局。

为什么不用「所有角色共用一份进程环境」
--------------------------------
共用会让两件事串起来：技能脚本改的文件落到同一处、env 里的密钥对所有技能可见。
隔离之后，一个技能把临时文件写坏、把某个变量改掉，都不会传染给下一个角色。

命令里可用的占位符：`{repo}`（仓库根）、`{ctx}`（本角色上下文目录）、`{role}`、`{date}`。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import kb_guard

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 允许传给子进程的环境变量（其余一律不传：密钥、账号、代理凭据都在“其余”里）
ENV_ALLOW = ("PATH", "PYTHONPATH", "PYTHONIOENCODING", "PYTHONUTF8", "LANG", "LC_ALL", "TZ")



def techanly_root() -> Optional[Path]:
    """techAnly-summary 的根目录（技能子进程要跑它的探针）。

    解析顺序：`TECHANLY_ROOT` → 从本仓库向上找 `techAnly-summary` 或
    `projects/AnchorStructor/techAnly-summary`（最多 6 层）。
    为什么不在配置里写死相对路径：仓库布局有「并排」和「AnchorStructor 子项目」两种，
    写死一种，另一种就必然 degraded。
    """
    raw = os.environ.get("TECHANLY_ROOT")
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_dir() else None
    node = REPO_ROOT
    for _ in range(6):
        for cand in (node / "techAnly-summary",
                     node / "projects" / "AnchorStructor" / "techAnly-summary"):
            if cand.is_dir():
                return cand
        if node.parent == node:
            break
        node = node.parent
    return None


def data_roots() -> Dict[str, str]:
    """主进程的真实数据根（只读），显式传给技能子进程。

    为什么需要：`data_hub` 的库和缓存按 `~/.local/share/datahub` 找。子进程 HOME 一旦隔离到
    角色目录，它就会找到**另一份（空的）库**，照样返回“成功”，只是 250 个交易日变成 32 个、
    分位从 0.076 变成 0.531——数字看着正常，结论是错的。所以路径类变量要显式传，
    密钥类变量继续一律不传。
    """
    home = Path(os.path.expanduser("~"))          # 注意：这是主进程的 HOME，不是子进程的
    out: Dict[str, str] = {}
    for key, path in (("DATAHUB_HOME", home / ".local" / "share" / "datahub"),
                      ("DATAHUB_CACHE_ROOT", home / ".local" / "share" / "datahub"
                       / "data_hub_cache")):
        if path.is_dir():
            out[key] = str(path)
    for key in ("DB_PATH", "LOCAL_DB_DIR", "DATAHUB_LEGACY_DB"):
        value = os.environ.get(key)
        if value:
            out[key] = str(value)
    return out

def ctx_root() -> Path:
    """角色上下文根：`SKILL_CTX_ROOT` 或仓库内 `.skill_ctx`。"""
    raw = os.environ.get("SKILL_CTX_ROOT") or ""
    root = Path(raw).expanduser() if raw else REPO_ROOT / ".skill_ctx"
    if not root.is_absolute():
        root = REPO_ROOT / root
    return root


def _safe(name: str) -> str:
    """角色名转目录名：只留字母数字下划线与中文，其余替成下划线。"""
    text = re.sub(r"[^\w\u4e00-\u9fa5-]+", "_", str(name or "role")).strip("_")
    return text or "role"


def role_ctx(role: str) -> Path:
    """本角色的上下文目录（独立、按角色名区分，不存在就建）。"""
    path = ctx_root() / _safe(role)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _env_for(role: str, ctx: Path, extra: Optional[Dict[str, str]]) -> Dict[str, str]:
    extra_clean = {}
    for key, value in (extra or {}).items():
        text = str(value)
        for ph, rep in (("{repo}", str(REPO_ROOT)), ("{ctx}", str(ctx)),
                        ("{role}", str(role))):
            text = text.replace(ph, rep)
        extra_clean[str(key)] = text
    env = {k: os.environ[k] for k in ENV_ALLOW if os.environ.get(k)}
    env.update({k: v for k, v in data_roots().items() if k not in (extra or {})})
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["HOME"] = str(ctx)                 # 技能脚本写 ~ 也只落在自己的上下文里
    env["TMPDIR"] = str(ctx)
    env["ROLE_ID"] = str(role)             # 脚本能知道“我是替哪个角色在跑”
    env["SKILL_CTX"] = str(ctx)
    for key, value in extra_clean.items():
        if str(key).upper() in ("LLM_TOKEN", "AUDIT_LLM_TOKEN", "PANEL_TOKEN"):
            continue                       # 配置里也不许把密钥传下去
        env[key] = value
    return env



# ───────────────────────────────────────────── 缓存（按角色、按日）
def _cache_key(role: str, name: str, cmd: str, date: str, extra: Dict[str, str]) -> str:
    """缓存键：角色 + 技能 + 命令 + 日期 + 显式 env 一起哈希。

    **角色必须进键**：同一个技能被两个角色绑定时结果不能互相复用，否则隔离就漏了；
    **日期必须进键**：日频数据按日变，跨日复用等于拿昨天的数字当今天。
    """
    raw = "|".join([str(role), str(name), str(cmd), str(date),
                    json.dumps(extra or {}, sort_keys=True, ensure_ascii=False)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def cache_path(role: str, key: str) -> Path:
    return role_ctx(role) / "cache" / f"{key}.json"


def _cache_read(path: Path, ttl: float) -> Optional[Dict[str, Any]]:
    if ttl <= 0:
        return None
    try:
        if (time.time() - path.stat().st_mtime) > ttl:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _cache_write(path: Path, payload: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass                                # 写缓存失败不影响这次结果

def run(role: str, name: str, spec: Dict[str, Any],
        date: str = "", params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """跑一个技能命令；返回 `{ok, text, data, reason, sec, cmd, ctx}`，绝不抛给调用方。

    `params` 是调用方给的额外占位符（如 `{"code": "000300.SH"}`），用来让**同一个技能、
    同一份配置**按不同标的执行——标的必须由调用方统一指定，不能写死在每个角色里，
    否则风控验的标的和分析席看的标的可能不是同一个，风控结论就套不上。
    """
    exec_spec = spec.get("exec") if isinstance(spec.get("exec"), dict) else spec
    cmd = str(exec_spec.get("cmd") or "").strip()
    out: Dict[str, Any] = {"skill": str(name), "role": str(role), "cmd": cmd,
                           "ok": False, "text": "", "data": None, "reason": "", "sec": 0.0}
    if not cmd:
        out["reason"] = "未配置 exec.cmd"
        return out
    ctx = role_ctx(role)
    out["ctx"] = str(ctx)
    tech = techanly_root()
    if "{techanly}" in cmd and tech is None:
        out["reason"] = "找不到 techAnly-summary：设 TECHANLY_ROOT，或让它与本仓并排 / 落在 projects/AnchorStructor 下"
        return out
    touched = {"repo": str(REPO_ROOT), "ctx": str(ctx), "role": str(role), "date": str(date)}
    if tech is not None:
        touched["techanly"] = str(tech)
    for key, value in (params or {}).items():
        if re.fullmatch(r"\w+", str(key or "")):
            touched[str(key)] = str(value)
    for key, value in touched.items():
        cmd = cmd.replace("{" + key + "}", value)
    leftover = re.search(r"\{(\w+)\}", cmd)
    if leftover:
        # 占位符没人给值：宁可这次 degraded 并说清楚缺什么，也不把 `{code}` 当参数喂给脚本
        out["reason"] = "命令里还有未解析的占位符 {%s}：调用方没给值" % leftover.group(1)
        return out
    timeout = float(exec_spec.get("timeout_s") or 60)
    max_out = int(exec_spec.get("max_output_chars") or 4000)
    env = _env_for(role, ctx, exec_spec.get("env") if isinstance(exec_spec.get("env"), dict) else {})
    env["SKILL_NAME"] = str(name)
    env["SKILL_DATE"] = str(date)

    ttl = float(86400 if exec_spec.get("cache_ttl_s") is None else exec_spec["cache_ttl_s"])   # 默认按日；显式 0 = 关闭（不能写成 `or 86400`，0 会被吞掉）
    key = _cache_key(role, name, cmd, date,
                     exec_spec.get("env") if isinstance(exec_spec.get("env"), dict) else {})
    path = cache_path(role, key)
    hit = _cache_read(path, ttl)
    if isinstance(hit, dict) and hit.get("ok"):
        hit = dict(hit)
        hit["cached"] = True
        hit["skill"] = str(name)
        hit["role"] = str(role)
        return hit

    t0 = time.time()
    with kb_guard.locked(role):            # 同一角色串行：不并发抢同一个上下文目录
        try:
            argv = cmd if exec_spec.get("shell") else shlex.split(cmd)
            proc = subprocess.run(argv, cwd=str(ctx), env=env, capture_output=True,
                                  text=True, timeout=timeout, shell=bool(exec_spec.get("shell")))
        except subprocess.TimeoutExpired:
            out["reason"] = f"命令超时（>{timeout:.0f}s）"
            out["sec"] = round(time.time() - t0, 2)
            return out
        except (OSError, ValueError) as exc:
            out["reason"] = f"命令起不来：{type(exc).__name__}: {exc}"
            out["sec"] = round(time.time() - t0, 2)
            return out
    out["sec"] = round(time.time() - t0, 2)
    stdout = (proc.stdout or "").strip()
    if len(stdout) > max_out:
        stdout = stdout[:max_out]
        out["truncated"] = True
    if proc.returncode != 0:
        tail = ((proc.stderr or proc.stdout) or "").strip()[-300:]
        out["reason"] = f"退出码 {proc.returncode}：{tail}"
        return out
    if not stdout:
        out["reason"] = "命令没有输出"
        return out
    out["text"] = stdout
    out["ok"] = True
    try:
        parsed = json.loads(stdout)
        if isinstance(parsed, (dict, list)):
            out["data"] = parsed
    except ValueError:
        pass                                # 不是 JSON 也算成功：原样给模型看
    # 解析之后再缓存：先缓存会把 `data` 漏掉，命中缓存的角色拿到的永远是 text（结构化结果丢失）
    _cache_write(path, out)                # 只缓存成功结果：失败下次还要重试
    return out


def render(result: Dict[str, Any], max_chars: int = 800) -> str:
    """把执行结果渲染成注入用的小块；失败也写清原因，不装成“没这回事”。"""
    name = result.get("skill") or "技能"
    if not result.get("ok"):
        return f"【技能实测：{name}】未执行（{result.get('reason') or '未知原因'}）。"
    data = result.get("data")
    body = (json.dumps(data, ensure_ascii=False) if data is not None else str(result.get("text") or ""))
    body = body[:max_chars]
    return (f"【技能实测：{name}】用时 {result.get('sec')}s，输出（原样，未加工）：\n{body}")
