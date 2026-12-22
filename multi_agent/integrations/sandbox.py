"""任务级隔离沙箱：给 tester 这类"会执行测试"的能力提供每任务一份的运行环境。

为什么要有
----------
测试能力原来直接在目标仓里跑 pytest：

    subprocess.run([sys.executable, "-m", "pytest", ...], cwd=repo_root)

``cwd`` 是真实仓库、子进程继承全部环境变量、共用同一解释器。于是：

- 测试里没做隔离的用例会把快照/缓存/状态文件写进真实仓（多 agent 并发跑片时还会
  互相看见对方的中间产物）；
- ``DATAHUB_ROOT``、数据库路径、token 这类变量原样透传，测试一旦碰真实数据就写真实数据；
- 测试若装包、写用户缓存，会影响同一台机器上的其他项目。

做法
----
1. **代码副本**：git 仓库走 ``worktree``（只读 tracked 文件很快）；工作区有未提交改动时用
   ``git stash create`` 生成临时 commit（不改变工作区）再挂 worktree，未跟踪文件逐个复制；
   非 git 目录整体复制。
2. **环境副本**：子进程只拿白名单变量（PATH/LANG/TZ/代理/证书），``HOME``、``TMPDIR``、
   ``XDG_*`` 全部指向沙箱根，``PYTHONPATH`` 指向副本，``PYTHONNOUSERSITE=1``。
3. **收尾**：``git worktree remove --force`` 后删除沙箱根；失败补 ``worktree prune``，
   不在源仓留下 worktree 元数据。

边界
----
- 不做容器后端：本机没有 docker/podman，写一个跑不起来的后端等于假隔离。CI 的 GitHub
  runner 本身是一次性容器，容器级隔离由它提供；将来要加容器只需新增 backend，``run``
  的契约不变。
- 隔离的是文件系统与进程环境，不隔离网络与内核（没有 namespace 权限）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

#: 子进程允许继承的变量：只留跑命令必需、且不含路径/凭据的项。
ENV_ALLOW: Sequence[str] = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "SYSTEMROOT",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "http_proxy", "https_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
)

#: 复制整目录时跳过的东西：依赖、缓存、版本库、其他沙箱。
COPY_SKIP = {
    ".git", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".tox", ".venv", "venv", ".pr-wt", ".sandbox-tests",
}

#: 项目可用 release.gate.json 的 sandbox.env 把数据路径指进沙箱：值里的 {sandbox} 会替换。
SANDBOX_PLACEHOLDER = "{sandbox}"


class SandboxError(RuntimeError):
    """沙箱创建/收尾失败——调用方应把任务判失败，不能退回原地执行。"""


def _git(root: Path, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          text=True, timeout=timeout)


def _copy_tree(source: Path, dest: Path) -> None:
    """整体复制（非 git 目录 / 显式 copy 模式）。"""
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns(*COPY_SKIP),
                    symlinks=True, dirs_exist_ok=True)


class Sandbox:
    """一个任务的隔离执行环境（用 with 语句最省心）。"""

    def __init__(self, source: Path, *, name: str = "task", base: Optional[Path] = None,
                 copy: str = "auto", env_extra: Optional[Dict[str, str]] = None) -> None:
        self.source = Path(source).resolve()
        self.name = "".join(ch if ch.isalnum() or ch in "-_" else "-"
                            for ch in str(name))[:40] or "task"
        self.base = Path(base) if base else Path(
            os.environ.get("MULTI_AGENT_SANDBOX_DIR")
            or Path(tempfile.gettempdir()) / "multi_agent_sandbox")
        self.copy = copy if copy in ("auto", "copy") else "auto"
        self.env_extra = {str(k): str(v) for k, v in (env_extra or {}).items()}
        self.root: Optional[Path] = None
        self.repo: Optional[Path] = None
        self._backend = ""
        self._dirty = False
        self._git_source = (self.source / ".git").exists()

    # ---- 生命周期 ----

    def __enter__(self) -> "Sandbox":
        return self.prepare()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def prepare(self) -> "Sandbox":
        if self.root is not None:
            return self
        if not self.source.is_dir():
            raise SandboxError(f"源码目录不存在：{self.source}")
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            root = Path(tempfile.mkdtemp(prefix=f"{self.name}-", dir=str(self.base)))
        except OSError as exc:
            raise SandboxError(f"沙箱目录创建失败：{exc}") from exc
        self.root = root
        for sub in ("home", "tmp", "data"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        try:
            self._materialize(root / "repo")
        except Exception:
            self.close()
            raise
        return self

    def _materialize(self, dest: Path) -> None:
        if self._git_source and self.copy == "auto":
            self._backend = "worktree"
            self.repo = self._worktree(dest)
        else:
            self._backend = "copy"
            _copy_tree(self.source, dest)
            self.repo = dest
        if not self.repo.is_dir():
            raise SandboxError(f"副本目录未生成：{dest}")

    def _worktree(self, dest: Path) -> Path:
        """挂一个 worktree；工作区有改动时先把改动变成一个临时 commit。"""
        rev = "HEAD"
        staged = _git(self.source, "stash", "create")
        if staged.returncode == 0 and staged.stdout.strip():
            rev = staged.stdout.strip()
            self._dirty = True
        last = ""
        for attempt in range(3):
            res = _git(self.source, "worktree", "add", "--detach", "--force",
                       str(dest), rev)
            if res.returncode == 0:
                break
            last = (res.stderr or res.stdout or "").strip()
            # 并发建 worktree 会抢 .git/worktrees 锁，退避重试即可
            time.sleep(0.2 * (attempt + 1))
        else:
            raise SandboxError(f"worktree 创建失败：{last}")
        self._copy_untracked(dest)
        return dest

    def _copy_untracked(self, dest: Path) -> None:
        res = _git(self.source, "ls-files", "-z", "--others", "--exclude-standard")
        if res.returncode != 0 or not res.stdout:
            return
        for rel in res.stdout.split("\0"):
            if not rel:
                continue
            src = self.source / rel
            dst = dest / rel
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            except OSError:
                # 未跟踪文件复制失败不阻断：测试里缺文件会直接报错，比带着污染跑更有用
                continue

    def close(self) -> None:
        if self.root is None:
            return
        if self._backend == "worktree" and self.repo is not None:
            removed = _git(self.source, "worktree", "remove", "--force", str(self.repo))
            if removed.returncode != 0:
                _git(self.source, "worktree", "prune")
        shutil.rmtree(self.root, ignore_errors=True)
        self.root = None
        self.repo = None

    # ---- 使用 ----

    @property
    def path(self) -> Path:
        if self.repo is None:
            raise SandboxError("沙箱尚未 prepare()")
        return self.repo

    def env(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        if self.root is None:
            raise SandboxError("沙箱尚未 prepare()")
        home, tmp = self.root / "home", self.root / "tmp"
        env: Dict[str, str] = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["HOME"] = str(home)
        env["TMPDIR"] = env["TMP"] = env["TEMP"] = str(tmp)
        env["XDG_CACHE_HOME"] = str(home / ".cache")
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["XDG_DATA_HOME"] = str(home / ".local" / "share")
        env["XDG_STATE_HOME"] = str(home / ".local" / "state")
        env["PYTHONPATH"] = str(self.path)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        for key, value in self.env_extra.items():
            env[key] = value.replace(SANDBOX_PLACEHOLDER, str(self.root))
        env.update({str(k): str(v) for k, v in (extra or {}).items()})
        return env

    def run(self, cmd: Sequence[str], *, timeout: float = 900.0,
            cwd: Optional[Path] = None,
            extra_env: Optional[Dict[str, str]] = None
            ) -> subprocess.CompletedProcess:
        return subprocess.run([str(x) for x in cmd], cwd=str(cwd or self.path),
                              env=self.env(extra_env), capture_output=True,
                              text=True, timeout=timeout)

    def info(self) -> Dict[str, Any]:
        return {"isolated": True, "backend": self._backend,
                "root": str(self.root) if self.root else "",
                "dirty": self._dirty}


def sandbox_config(rules: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从项目规则里取 sandbox 段，缺省即「开启 + auto 复制 + 无额外环境变量」。"""
    conf = (rules or {}).get("sandbox") or {}
    if not isinstance(conf, dict):
        return {}
    return conf


def run_isolated(source: Path, cmd: Sequence[str], *, name: str = "task",
                 timeout: float = 900.0, rules: Optional[Dict[str, Any]] = None,
                 enabled: Optional[bool] = None
                 ) -> Dict[str, Any]:
    """给能力层的一步到位入口：开沙箱跑命令，返回回执片段（不抛异常）。

    返回键：``ok``、``code``、``stdout``、``stderr``、``out``、``isolation``；
    沙箱本身失败时 ``ok=False``、``error="sandbox_failed: ..."``，调用方必须判失败——
    不允许退回原地执行（那等于静默失去隔离）。
    """
    conf = sandbox_config(rules)
    if enabled is None:
        enabled = bool(conf.get("enabled", True))
    if not enabled:
        try:
            proc = subprocess.run([str(x) for x in cmd], cwd=str(source),
                                  capture_output=True, text=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"ok": False, "code": None, "out": "", "isolation": {"isolated": False},
                    "error": f"exec_failed: {exc}"}
        out = (proc.stdout or "") + (proc.stderr or "")
        return {"ok": proc.returncode == 0, "code": proc.returncode, "out": out,
                "stdout": proc.stdout or "", "stderr": proc.stderr or "",
                "isolation": {"isolated": False}}
    try:
        with Sandbox(source, name=name, copy=str(conf.get("copy") or "auto"),
                     env_extra=conf.get("env")) as box:
            proc = box.run(cmd, timeout=timeout)
            return {"ok": proc.returncode == 0, "code": proc.returncode,
                    "out": (proc.stdout or "") + (proc.stderr or ""),
                    "stdout": proc.stdout or "", "stderr": proc.stderr or "",
                    "isolation": box.info()}
    except SandboxError as exc:
        return {"ok": False, "code": None, "out": "",
                "isolation": {"isolated": True, "backend": "failed"},
                "error": f"sandbox_failed: {exc}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": None, "out": "",
                "isolation": {"isolated": True, "backend": "worktree"},
                "error": f"timeout {timeout:g}s"}
    except OSError as exc:
        return {"ok": False, "code": None, "out": "",
                "isolation": {"isolated": True, "backend": "worktree"},
                "error": f"exec_failed: {exc}"}