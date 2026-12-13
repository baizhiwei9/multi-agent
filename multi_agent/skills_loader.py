"""技能加载适配层 + 受限拉取。

**为什么需要适配**：SKILL.md 是跨平台标准（Claude Code / OpenClaw / Hermes 共用），
文件能直接拷进来；但"能读"不等于"能跑"——正文里调用的工具名是各家运行时的名字
（`read_file`、`web_search`、`shell`），必须映射到本框架的 `capability.action`，
映射不上就标 **不可用**，不静默失败。

**为什么拉取要单独收紧**：社区技能里 62% 的恶意样本不含代码，恶意指令写在正文
自然语言里，代码扫描扫不出来。所以 `fetch()` 只允许白名单源、只落到 `_incoming/`、
**绝不自动挂载**，必须留一步人工审阅。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT_ENV = "MULTI_AGENT_SKILLS_ROOT"
SOURCES_ENV = "MULTI_AGENT_SKILL_SOURCES"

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


def default_root() -> Path:
    return Path(os.environ.get(ROOT_ENV) or (Path.cwd() / "skills")).expanduser().resolve()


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
        if not child.is_dir() or not f.is_file():
            continue
        meta = _parse(f.read_text(encoding="utf-8", errors="replace"), child.name)
        declared = list(meta["tools"]) or _detect_tools(f.read_text(encoding="utf-8", errors="replace"))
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


def _source_allowed(source: str) -> bool:
    pats = _sources()
    if not pats:
        return False
    return any(source.startswith(p) or source.rstrip("/") == p.rstrip("/") for p in pats)


def fetch(source: str, *, dest: Optional[str] = None, timeout: float = 180) -> Dict[str, Any]:
    """从白名单源拉一个技能到 `_incoming/`，**不挂载**，返回待审信息。

    源白名单由 `MULTI_AGENT_SKILL_SOURCES` 提供（逗号分隔，按前缀匹配，
    如 `https://github.com/baizhiwei9/` 或本地 `/opt/skills-src`）。
    """
    if not _source_allowed(source):
        return {"ok": False, "error": f"源不在白名单（{SOURCES_ENV} 未配置或不匹配）",
                "pending_review": False}
    root = default_root()
    incoming = root / "_incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    name = dest or source.rstrip("/").split("/")[-1].replace(".git", "")
    target = incoming / name
    if target.exists():
        return {"ok": False, "error": f"目标已存在: {target}", "pending_review": False}
    try:
        p = subprocess.run(["git", "clone", "--depth", "1", source, str(target)],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"clone 超时（{timeout}s）", "pending_review": False}
    except (FileNotFoundError, OSError) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "pending_review": False}
    if p.returncode != 0:
        return {"ok": False, "error": (p.stderr or "")[:400], "pending_review": False}
    found = scan(target)
    review = []
    for it in found["items"]:
        body = (target / it["dir"] / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        review.append({"name": it["name"], "chars": len(body),
                       "ok": it["ok"], "reasons": it["reasons"],
                       "needs_human_read": True})   # 正文必须人读一遍再挂
    return {"ok": True, "path": str(target), "skills": review,
            "pending_review": True,
            "note": "已拉取但未挂载：先人读 SKILL.md 正文，确认无外发/提权指令后再移出 _incoming"}