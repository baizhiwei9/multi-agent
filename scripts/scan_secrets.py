#!/usr/bin/env python3
"""密钥扫描：上传前跑一遍，防止把 Key / webhook 带进仓库或 PR。

    python scripts/scan_secrets.py              # 扫 git 已跟踪文件（默认）
    python scripts/scan_secrets.py --staged     # 只扫暂存区（pre-commit 用）
    python scripts/scan_secrets.py --all        # 扫工作区所有文件（含未跟踪）
    python scripts/scan_secrets.py --history    # 扫全部 git 历史（发版/审计用）

命中返回 1，干净返回 0；输出只显示掩码，不回显完整密钥。

放 Key 的正确位置（都不进 git）：
    config/llm.local.json   （已 gitignore）
    export LLM_TOKEN=...    （环境变量）
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

#: (名字, 正则)。只收"形状明确"的，避免把普通字符串误报。
PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("LLM Key（sk-）", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("GitHub Token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("飞书 webhook", re.compile(r"open\.feishu\.cn/open-apis/bot/v2/hook/[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}")),
    ("企业微信 webhook", re.compile(r"qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9-]{10,}")),
    ("Slack webhook", re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/]{20,}")),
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
            if p.suffix.lower() in _SKIP_EXT or str(p) in ignored:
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
        if p.suffix.lower() in _SKIP_EXT:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        _scan_text(str(p), text, hits)


def _scan_history(root: Path, hits: List[str]) -> None:
    names = "|".join(rx.pattern for _, rx in PATTERNS)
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="密钥扫描（只看形状明确的 Key，输出掩码）")
    ap.add_argument("--root", default=".", help="仓库根目录")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="只扫暂存区")
    g.add_argument("--all", action="store_true", help="扫工作区所有文件（含未跟踪）")
    g.add_argument("--history", action="store_true", help="扫全部 git 历史")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    hits: List[str] = []
    if args.history:
        _scan_history(root, hits)
    elif args.staged:
        for path, text in _iter_staged(root):
            _scan_text(path, text, hits)
    elif args.all:
        _scan_files(_iter_all(root), hits)
    else:
        _scan_files(_iter_tracked(root), hits)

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
