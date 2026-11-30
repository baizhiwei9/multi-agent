"""知识库访问锁与目录边界：防止同一 Agent 多角色并发时读串、读越界、读到半截文件。

三条保护
--------
1. **角色锁**：每个 capability 一把 `RLock`，同一角色的检索串行（并发调用不会交错读同一目录）；
   不同角色各用各的锁，不互相阻塞。
2. **目录边界**：目录必须落在允许根内（默认仓库根；可用 `KB_ROOTS` 用 `os.pathsep` 追加），
   `..` 与符号链接都会先 `resolve()` 再判，越界直接拒绝——不允许一个角色顺手读别人的目录。
3. **读锁**：读文件时加共享锁（`fcntl.LOCK_SH`，无 fcntl 的平台跳过），
   外部程序正在写这个文件时不会读到半截内容。

失败不抛给辩论：调用方拿到 `GuardError` 后写一句“未注入（原因）”，不编内容。
"""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional

try:  # 非 POSIX 平台没有 fcntl，读锁降级为普通读
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

REPO_ROOT = Path(__file__).resolve().parents[2]

_ALL_LOCKS = threading.RLock()
_ROLE_LOCKS: Dict[str, threading.RLock] = {}


class GuardError(RuntimeError):
    """目录/读取被拒绝：调用方应把它变成“未注入 + 原因”，而不是抛给上层。"""


def allowed_roots() -> List[Path]:
    """允许的知识库根：默认仓库根；`KB_ROOTS` 可加（os.pathsep 分隔）。"""
    env = os.environ.get("KB_ROOTS") or ""
    roots = [Path(p).expanduser().resolve() for p in env.split(os.pathsep) if p.strip()]
    return roots or [REPO_ROOT]


def resolve_dir(raw: str) -> Path:
    """把配置里的目录解析成绝对路径，并校验边界。"""
    text = str(raw or "").strip()
    if not text:
        raise GuardError("未配置目录")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    path = path.resolve()                      # 先解析，符号链接也逃不出去
    roots = allowed_roots()
    if not any(path == root or root in path.parents for root in roots):
        raise GuardError(f"目录越界（允许根：{'、'.join(str(r) for r in roots)}；"
                         "确需外部目录请设置 KB_ROOTS）")
    if not path.is_dir():
        raise GuardError("目录不存在或不是目录")
    return path


def resolve_file(raw: str, roots: Optional[List[Path]] = None) -> Path:
    """把配置里的**文件**解析成绝对路径并校验边界（技能文档用；目录用 resolve_dir）。"""
    text = str(raw or "").strip()
    if not text:
        raise GuardError("未配置文件")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    path = path.resolve()
    allowed = roots or allowed_roots()
    if not any(path == root or root in path.parents for root in allowed):
        raise GuardError("文件越界（不在允许根内）")
    if not path.is_file():
        raise GuardError("文件不存在或不是文件")
    return path


def role_lock(role: str) -> "threading.RLock":
    """同一角色一把锁（懒创建）；不同角色互不阻塞。"""
    key = str(role or "-")
    with _ALL_LOCKS:
        return _ROLE_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def locked(role: str) -> Iterator[None]:
    with role_lock(role):
        yield


def read_text(path: Path) -> str:
    """带共享读锁地读一个文本文件；读不到就抛 GuardError。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            if fcntl is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
                except OSError:
                    pass
            try:
                return fh.read()
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
    except OSError as exc:
        raise GuardError(f"读不了 {path.name}：{exc}") from exc