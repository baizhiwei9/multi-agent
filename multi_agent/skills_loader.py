"""技能加载适配层 + 受限拉取。

**为什么需要适配**：SKILL.md 是跨平台标准（Claude Code / OpenClaw / Hermes 共用），
文件能直接拷进来；但"能读"不等于"能跑"——正文里调用的工具名是各家运行时的名字
（`read_file`、`web_search`、`shell`），必须映射到本框架的 `capability.action`，
映射不上就标 **不可用**，不静默失败。

**为什么拉取要单独收紧**：社区技能里 62% 的恶意样本不含代码，恶意指令写在正文
自然语言里，代码扫描扫不出来。所以 `fetch()` 只允许白名单源、只落到 `_incoming/`、
**绝不自动挂载**，必须留一步人工审阅。

边界（全部是硬校验，不是提示）：
- 源：URL 按 scheme/host 小写、路径按目录边界比较（`/tmp/allowed` 不会放行
  `/tmp/allowed-evil`）；本地路径 `resolve()` 后必须是白名单目录本身或后代。
- 落点：`dest` 只能是**单个目录名**，解析（含软链接）后必须正好在 `_incoming/` 下。
- 体积：下载、压缩包成员数、解压总量都有上限；解压逐个成员流式写盘，
  挡绝对路径、`..`、符号链接/硬链接（不依赖 Python 3.12 的 `filter="data"`）。
- 本地目录拷贝同样跳过链接并受体积/文件数上限约束。
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

ROOT_ENV = "MULTI_AGENT_SKILLS_ROOT"
SOURCES_ENV = "MULTI_AGENT_SKILL_SOURCES"
MAX_BYTES_ENV = "MULTI_AGENT_FETCH_MAX_BYTES"
MAX_MEMBERS_ENV = "MULTI_AGENT_FETCH_MAX_MEMBERS"
MAX_EXTRACTED_ENV = "MULTI_AGENT_FETCH_MAX_EXTRACTED_BYTES"

DEFAULT_MAX_BYTES = 64 * 1024 * 1024          # 单个下载/本地包上限
DEFAULT_MAX_MEMBERS = 2000                    # 压缩包成员数上限
DEFAULT_MAX_EXTRACTED = 256 * 1024 * 1024     # 解压后总量上限
MAX_SKILL_MD_BYTES = 512 * 1024               # 只读这么多正文，防超大文件

#: 角色表：Agent 注册时按这个挂 capability/action
ROLE_ACTIONS: Dict[str, List[str]] = {"skills": ["fetch"]}
ROLE_DESCRIPTION = ("受限技能拉取：白名单源、只落 _incoming、大小/数量上限、"
                    "解压挡穿越与链接，绝不自动挂载")

#: 技能正文里的工具名 → 本框架 (capability, action)；None = 本框架没有这个能力
TOOL_MAP: Dict[str, Optional[Sequence[str]]] = {
    "shell": ("shell", "run"),
    "exec": ("shell", "run"),
    "bash": ("shell", "run"),
    "grep": ("shell", "run"),
    "find": ("shell", "run"),
    "read_file": ("shell", "run"),
    "list_dir": ("shell", "run"),
    "ssh": ("shell", "ssh"),
    # 本框架暂无对应能力：装进来也只能标不可用，而不是假装能跑
    "web_search": None,
    "browser": None,
    "http_request": None,
    "memory_store": None,
    "memory_recall": None,
}

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_SCP_LIKE = re.compile(r"^[A-Za-z0-9_.-]+@[^:/\s]+:")


def role_manifest() -> List[Dict[str, Any]]:
    """给 Agent/manifest 用的角色声明。"""
    return [{"name": name, "actions": list(actions),
             "description": ROLE_DESCRIPTION}
            for name, actions in ROLE_ACTIONS.items()]


def default_root() -> Path:
    return Path(os.environ.get(ROOT_ENV) or (Path.cwd() / "skills")).expanduser().resolve()


def _cap(env_name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(env_name) or default))
    except (TypeError, ValueError):
        return default


def _read_text(path: Path, limit: int = MAX_SKILL_MD_BYTES) -> str:
    with open(path, "rb") as f:
        raw = f.read(limit)
    return raw.decode("utf-8", errors="replace")


def _parse(text: str, fallback: str) -> Dict[str, Any]:
    """只解析 frontmatter 需要的字段，不引 yaml。"""
    meta: Dict[str, Any] = {"name": fallback, "description": "", "tags": [],
                            "tools": [], "requires": {}}
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            fm, text = parts[1], parts[2]
            in_req = False
            for line in fm.splitlines():
                if not line.strip():
                    continue
                indented = line.startswith((" ", "\t"))
                key, _, value = line.strip().partition(":")
                key, value = key.strip().lower(), value.strip().strip("\"'")
                if key == "requires" and not indented:
                    meta["requires"] = {}
                    in_req = True
                    continue
                if in_req and indented:
                    if key in ("bins", "env"):
                        meta["requires"][key] = [t.strip() for t in value.split(",") if t.strip()]
                    continue
                if not indented:
                    in_req = False
                if key == "name" and value:
                    meta["name"] = value
                elif key == "description":
                    meta["description"] = value
                elif key == "tags":
                    meta["tags"] = [t.strip().strip("\"'[]") for t in value.split(",") if t.strip()]
                elif key in ("tools", "tools_required"):
                    meta["tools"] = [t.strip().strip("\"'[]") for t in value.split(",") if t.strip()]
    return meta


def _gate(requires: Dict[str, Any]) -> List[str]:
    """门控：技能声明需要的二进制/环境变量缺了就标不可用（不报错、不跳过检查）。"""
    missing: List[str] = []
    for b in requires.get("bins") or []:
        if not shutil.which(b):
            missing.append(f"bins:{b}")
    for e in requires.get("env") or []:
        if not os.environ.get(e):
            missing.append(f"env:{e}")
    return missing


def scan(root: Optional[Path | str] = None,
         role_allow: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """扫技能目录，返回每个技能的可用性判断（含映射结果与拒绝原因）。"""
    base = Path(root).expanduser().resolve() if root else default_root()
    if not base.exists():
        return {"root": str(base), "items": [], "note": "技能目录不存在"}
    items: List[Dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        f = child / "SKILL.md"
        if not child.is_dir() or child.is_symlink() or not f.is_file():
            continue
        body = _read_text(f)
        meta = _parse(body, child.name)
        declared = list(meta["tools"]) or _detect_tools(body)
        mapped, unmapped = [], []
        for t in declared:
            target = TOOL_MAP.get(t.lower())
            if target is None:
                unmapped.append(t)
            else:
                mapped.append({"tool": t, "capability": target[0], "action": target[1]})
        reasons: List[str] = []
        if unmapped:
            reasons.append("未映射工具: " + ", ".join(sorted(set(unmapped))))
        if role_allow is not None:
            bad = [m["capability"] for m in mapped if m["capability"] not in set(role_allow)]
            if bad:
                reasons.append("超出角色白名单: " + ", ".join(sorted(set(bad))))
        reasons.extend(_gate(meta["requires"]))
        items.append({"dir": child.name, "name": meta["name"],
                      "description": meta["description"], "tags": meta["tags"],
                      "tools": declared, "mapped": mapped,
                      "ok": not reasons, "reasons": reasons})
    return {"root": str(base), "items": items,
            "ok_count": sum(1 for i in items if i["ok"]), "total": len(items)}


def _detect_tools(body: str) -> List[str]:
    """正文没声明 tools 时，按出现过的工具名推断（保守：只认精确词）。"""
    low = body.lower()
    return [t for t in TOOL_MAP if f"`{t}`" in low or f" {t}(" in low or f" {t} " in low]


def _sources() -> List[str]:
    return [s.strip() for s in (os.environ.get(SOURCES_ENV) or "").split(",") if s.strip()]


def _url_like(value: str) -> bool:
    return "://" in value or bool(_SCP_LIKE.match(value))


def _norm_url(value: str) -> str:
    """URL 归一：scheme/host 小写、去尾部斜杠；路径保持大小写。"""
    parts = urlsplit(value)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(),
                       parts.path.rstrip("/"), "", ""))


def _within(target: Path, base: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def _resolve(value: str) -> Path:
    p = Path(value).expanduser()
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return p.absolute()


def _source_allowed(source: str) -> bool:
    pats = _sources()
    if not pats:
        return False
    src_is_url = _url_like(source)
    for p in pats:
        if _url_like(p):
            if not src_is_url:
                continue
            base, s = _norm_url(p), _norm_url(source)
            # 目录边界：相等或 base + "/" 前缀，`allowed` 不会放行 `allowed-evil`
            if s == base or s.startswith(base + "/"):
                return True
        else:
            if src_is_url:
                continue
            if _within(_resolve(source), _resolve(p)):
                return True
    return False


def _is_archive(source: str) -> bool:
    return source.lower().split("?", 1)[0].endswith((".zip", ".tar.gz", ".tgz", ".tar"))


def _safe_name(name: str) -> str:
    name = _UNSAFE_NAME.sub("-", name).strip(".-")
    return name or "skill"


def _resolve_dest(dest: Optional[str], source: str, incoming: Path) -> Tuple[Optional[Path], str]:
    """返回 (target, error)。dest 只允许单个目录名，且必须落在 _incoming 内。"""
    if dest is None:
        name = source.rstrip("/").split("/")[-1].replace(".git", "")
        for suffix in (".tar.gz", ".tgz", ".zip", ".tar"):
            if name.lower().endswith(suffix):
                name = name[:-len(suffix)]
                break
        name = _safe_name(name)
    else:
        if (dest in ("", ".", "..") or "/" in dest or "\\" in dest
                or dest.startswith(".")):
            return None, f"dest 只能是 _incoming 下的单个目录名: {dest!r}"
        name = dest
    incoming = incoming.resolve()
    target = (incoming / name).resolve()
    if target.parent != incoming:
        return None, f"dest 越界: {dest or name!r}"
    return target, ""


def _check_member_name(name: str) -> Optional[str]:
    rel = Path(name.replace("\\", "/"))
    if not name or rel.is_absolute() or ".." in rel.parts:
        return None
    if rel.parts and rel.parts[0] in ("", "."):
        rel = Path(*[p for p in rel.parts if p not in ("", ".")])
    return rel.as_posix() if rel.parts else None


def _copy_member(src, out: Path, budget: Dict[str, int]) -> int:
    written = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as f:
        while True:
            chunk = src.read(65536)
            if not chunk:
                break
            if budget["bytes"] + len(chunk) > budget["max_extracted"]:
                raise ValueError(f"解压总量超过上限 {budget['max_extracted']} 字节")
            budget["bytes"] += len(chunk)
            written += len(chunk)
            f.write(chunk)
    return written


def _safe_extract(archive: Path, dest: Path) -> Dict[str, int]:
    """逐成员安全解压：挡穿越/绝对路径/链接，限制成员数与解压总量。"""
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    budget = {"bytes": 0,
              "max_members": _cap(MAX_MEMBERS_ENV, DEFAULT_MAX_MEMBERS),
              "max_extracted": _cap(MAX_EXTRACTED_ENV, DEFAULT_MAX_EXTRACTED)}
    files = 0

    def take_slot() -> None:
        nonlocal files
        files += 1
        if files > budget["max_members"]:
            raise ValueError(f"压缩包成员数超过上限 {budget['max_members']}")

    if zipfile.is_zipfile(archive):        # 临时文件名没有后缀，靠 magic 判断
        with zipfile.ZipFile(archive) as z:
            for m in z.infolist():
                take_slot()
                mode = (m.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(mode):
                    continue                    # 链接一律不落盘
                rel = _check_member_name(m.filename)
                if rel is None or m.is_dir():
                    continue
                out = (dest / rel)
                if not _within(out.resolve(), dest_resolved):
                    continue
                with z.open(m) as src:
                    _copy_member(src, out, budget)
        return {"files": files, "bytes": budget["bytes"]}

    with tarfile.open(archive) as t:
        for m in t.getmembers():
            take_slot()
            if not m.isreg():
                continue                        # 链接/设备/管道一律不落盘
            rel = _check_member_name(m.name)
            if rel is None:
                continue
            out = (dest / rel)
            if not _within(out.resolve(), dest_resolved):
                continue
            src = t.extractfile(m)
            if src is None:
                continue
            with src:
                _copy_member(src, out, budget)
    return {"files": files, "bytes": budget["bytes"]}


def _safe_copy_dir(source: Path, target: Path) -> Dict[str, int]:
    """本地目录拷贝：跳过链接，限制文件数与总字节数。"""
    max_members = _cap(MAX_MEMBERS_ENV, DEFAULT_MAX_MEMBERS)
    max_bytes = _cap(MAX_EXTRACTED_ENV, DEFAULT_MAX_EXTRACTED)
    files = 0
    total = 0
    for root, dirs, names in os.walk(source, followlinks=False):
        root_p = Path(root)
        dirs[:] = [d for d in dirs if not (root_p / d).is_symlink()]
        for n in names:
            p = root_p / n
            if p.is_symlink() or not p.is_file():
                continue
            files += 1
            if files > max_members:
                raise ValueError(f"文件数超过上限 {max_members}")
            total += p.stat().st_size
            if total > max_bytes:
                raise ValueError(f"总大小超过上限 {max_bytes} 字节")
            out = target / p.relative_to(source)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, out)
    return {"files": files, "bytes": total}


def _download(url: str, dest: Path, timeout: float) -> int:
    import urllib.request

    max_bytes = _cap(MAX_BYTES_ENV, DEFAULT_MAX_BYTES)
    total = 0
    with urllib.request.urlopen(url, timeout=timeout) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"下载超过上限 {max_bytes} 字节")
            f.write(chunk)
    return total


def _assert_no_links(base: Path) -> None:
    for root, dirs, names in os.walk(base, followlinks=False):
        root_p = Path(root)
        for d in list(dirs):
            if (root_p / d).is_symlink():
                raise ValueError(f"技能包含符号链接目录: {root_p / d}")
        for n in names:
            if (root_p / n).is_symlink():
                raise ValueError(f"技能包含符号链接文件: {root_p / n}")


def _locate_skill_root(base: Path) -> Path:
    """解压/拷贝后找真正的技能根：自身有 SKILL.md 就是它，否则取唯一子目录。"""
    if (base / "SKILL.md").is_file():
        return base
    subs = [d for d in base.iterdir() if d.is_dir() and not d.name.startswith(".")
            and not d.is_symlink()]
    if len(subs) == 1 and (subs[0] / "SKILL.md").is_file():
        return subs[0]
    return base


def fetch(source: str, *, dest: Optional[str] = None, timeout: float = 180) -> Dict[str, Any]:
    """从白名单源拉一个技能到 `_incoming/`，**不挂载**，返回待审信息。

    支持三种源，覆盖 ClawHub / Hermes / 私有仓：
    - `https://…/x.git`（或任意 git URL）→ `git clone --depth 1 -- source target`
    - `https://…/x.zip|tar.gz|tgz` → 下载（有大小上限）后**安全解压**
    - 本地目录 → 受限拷贝（跳过链接、限制体积/文件数）

    源白名单由 `MULTI_AGENT_SKILL_SOURCES` 提供（URL 按目录边界、本地按真实路径）。
    无论哪种源，结果都落在 `skills/_incoming/<单层目录>/`，`pending_review=True`，
    **绝不自动挂载**。
    """
    if not _source_allowed(source):
        return {"ok": False, "error": f"源不在白名单（{SOURCES_ENV} 未配置或不匹配）",
                "pending_review": False,
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    root = default_root()
    incoming = root / "_incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    target, why = _resolve_dest(dest, source, incoming)
    if target is None:
        return {"ok": False, "error": why, "pending_review": False}
    if target.exists():
        return {"ok": False, "error": f"目标已存在: {target}", "pending_review": False}

    try:
        if os.path.isdir(source) and not _url_like(source):
            _safe_copy_dir(Path(source), target)
            how = "local-dir"
        elif _is_archive(source):
            tmp = incoming / f".{target.name}.download"
            try:
                if source.startswith(("http://", "https://", "file://")):
                    _download(source, tmp, timeout)
                elif _url_like(source):
                    return {"ok": False, "error": "压缩包只支持 http(s)/file 下载",
                            "pending_review": False}
                else:
                    max_bytes = _cap(MAX_BYTES_ENV, DEFAULT_MAX_BYTES)
                    if Path(source).stat().st_size > max_bytes:
                        return {"ok": False, "error": f"压缩包超过上限 {max_bytes} 字节",
                                "pending_review": False}
                    shutil.copyfile(source, tmp)      # 本地包是文件路径，不当 URL 处
                _safe_extract(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
            how = "archive"
        else:
            env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                   "GIT_TERMINAL_PROMPT": "0", "HOME": str(incoming)}
            p = subprocess.run(["git", "clone", "--depth", "1", "--",
                                source, str(target)],
                               capture_output=True, text=True, timeout=timeout, env=env)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or "")[:400])
            how = "git"
        _assert_no_links(target)
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        shutil.rmtree(target, ignore_errors=True)
        msg = f"clone 超时（{timeout}s）" if isinstance(e, subprocess.TimeoutExpired) \
            else f"{type(e).__name__}: {e}"
        return {"ok": False, "error": msg, "pending_review": False}

    skill_root = _locate_skill_root(target)
    found = scan(skill_root)
    review = []
    for it in found["items"]:
        body = _read_text(skill_root / it["dir"] / "SKILL.md")
        review.append({"name": it["name"], "chars": len(body),
                       "ok": it["ok"], "reasons": it["reasons"],
                       "needs_human_read": True})   # 正文必须人读一遍再挂
    if not review and (skill_root / "SKILL.md").is_file():
        body = _read_text(skill_root / "SKILL.md")
        meta = _parse(body, skill_root.name)
        review.append({"name": meta["name"], "chars": len(body), "ok": False,
                       "reasons": ["单技能包：需移动到 skills/<name>/ 后再挂载"],
                       "needs_human_read": True})
    if not review:
        shutil.rmtree(target, ignore_errors=True)
        return {"ok": False, "error": "包内没有可审阅的 SKILL.md",
                "pending_review": False}
    return {"ok": True, "how": how, "path": str(target), "skill_root": str(skill_root),
            "skills": review, "pending_review": True,
            "note": "已拉取但未挂载：先人读 SKILL.md 正文，确认无外发/提权指令后再移出 _incoming"}


def register(runtime: Any) -> None:
    runtime.add_handler("skills", "fetch",
                        lambda p, c: fetch(**{k: v for k, v in (p or {}).items()
                                              if k in {"source", "dest", "timeout"}}))
