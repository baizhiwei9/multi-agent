"""密钥扫描：上传前跑一遍，防止把 Key / webhook 带进仓库或 PR。

作为包内模块发布，发布流程不依赖源码仓库里的 scripts/ 目录。
输出只显示掩码，不回显完整密钥。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

#: (名字, 正则)。形状明确的 Key/webhook，加上 PEM 私钥和通用 secret 赋值。
PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("LLM Key（sk-）", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("GitHub Token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("飞书 webhook", re.compile(r"open\.feishu\.cn/open-apis/bot/v2/hook/[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}")),
    ("企业微信 webhook", re.compile(r"qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9-]{10,}")),
    ("Slack webhook", re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/]{20,}")),
    ("私钥（PEM）", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("通用密钥赋值", re.compile(
        r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|"
        r"client[_-]?secret|password|passwd)\b\s*[:=]\s*"
        r"['\"]([A-Za-z0-9_\-./+=]{12,})['\"]")),
]

#: 命中文本本身像占位符才放过（不要按整行放过，避免真 Key 跟着注释混过去）
_PLACEHOLDER = re.compile(
    r"(<[^>]*>|\*{3,}|x{8,}|X{8,}|your[-_ ]?|placeholder|example|把真实|填在这里|\$\{ENV:)"
)

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".pytest_cache", ".venv", "venv", "dist", "build"}
_SKIP_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".zip", ".gz", ".whl", ".so", ".pyc", ".db"}


def _mask(text: str) -> str:
    if len(text) <= 12:
        return text[:4] + "…"
    return f"{text[:6]}…{text[-4:]}"


def _iter_tracked(root: Path) -> Iterable[Path]:
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"],
                         capture_output=True)
    if out.returncode != 0:
        return
    for raw in out.stdout.split(b"\0"):
        if raw:
            yield root / raw.decode("utf-8", "replace")


def _ignored_paths(root: Path) -> set:
    """被 gitignore 的文件（例如本地 Key 文件）：`--all` 时跳过，避免误报自己人。"""
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--others",
                          "--ignored", "--exclude-standard"],
                         capture_output=True)
    if out.returncode != 0:
        return set()
    return {str(root / p.decode("utf-8", "replace"))
            for p in out.stdout.split(b"\0") if p}


def _iter_all(root: Path) -> Iterable[Path]:
    ignored = _ignored_paths(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink() or p.suffix.lower() in _SKIP_EXT or str(p) in ignored:
                continue
            yield p


def _iter_staged(root: Path) -> Iterable[Tuple[str, str]]:
    """暂存区新增行（pre-commit 只关心这次要提交的内容）。"""
    out = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--unified=0"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return
    path = "?"
    for line in out.stdout.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            yield path, line[1:]


def _scan_text(path: str, text: str, hits: List[str]) -> None:
    for name, rx in PATTERNS:
        for m in rx.finditer(text):
            value = m.group(0)
            if _PLACEHOLDER.search(value):
                continue
            hits.append(f"{path}: [{name}] {_mask(value)}")


def _scan_files(files: Iterable[Path], hits: List[str]) -> None:
    for p in files:
        if p.suffix.lower() in _SKIP_EXT or p.is_symlink():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        _scan_text(str(p), text, hits)


def _scan_history(root: Path, hits: List[str]) -> None:
    out = subprocess.run(["git", "-C", str(root), "log", "--all", "-p", "--no-color"],
                         capture_output=True, text=True)
    commit = "?"
    for line in (out.stdout or "").splitlines():
        if line.startswith("commit "):
            commit = line.split()[1][:8]
        elif line.startswith("+"):
            body = line[1:]
            for name, rx in PATTERNS:
                for m in rx.finditer(body):
                    value = m.group(0)
                    if _PLACEHOLDER.search(value):
                        continue
                    hits.append(f"commit {commit}: [{name}] {_mask(value)}")


def scan_repo(root: Path, mode: str = "tracked") -> List[str]:
    """扫描仓库，返回命中描述列表（已掩码）。mode: tracked/staged/all/history。"""
    root = Path(root).resolve()
    hits: List[str] = []
    if mode == "history":
        _scan_history(root, hits)
    elif mode == "staged":
        for path, text in _iter_staged(root):
            _scan_text(path, text, hits)
    elif mode == "all":
        _scan_files(_iter_all(root), hits)
    else:
        _scan_files(_iter_tracked(root), hits)
    return hits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="密钥扫描（输出掩码）")
    ap.add_argument("--root", default=".", help="仓库根目录")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="只扫暂存区")
    g.add_argument("--all", action="store_true", help="扫工作区所有文件（含未跟踪）")
    g.add_argument("--history", action="store_true", help="扫全部 git 历史")
    args = ap.parse_args(argv)
    mode = ("history" if args.history else "staged" if args.staged
            else "all" if args.all else "tracked")
    hits = scan_repo(Path(args.root), mode)
    for h in hits:
        print(h)
    if hits:
        print(f"\n发现 {len(hits)} 处疑似密钥：不要提交/上传；"
              f"改放 config/llm.local.json（gitignore）或环境变量。", file=sys.stderr)
        return 1
    print("清洁：没有发现硬编码密钥。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
