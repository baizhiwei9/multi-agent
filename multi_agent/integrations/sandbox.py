"""任务级隔离沙箱：给 tester 这类"会执行测试"的能力提供每任务一份的运行环境。

两级隔离
--------
1. **namespace（高安全，优先）**：本机有 ``bwrap`` 且内核允许 unprivileged user
   namespace 时，用 bubblewrap 新建 mount/user/PID/network/IPC/UTS namespace，只把
   当前沙箱目录挂到 ``/sandbox``，系统目录只读挂载；``/root``、``/home``、原仓路径
   和宿主机 ``/tmp`` 都不可见。
2. **process（低安全，降级）**：``bwrap`` 不可用且允许降级时，退回到代码副本 +
   白名单环境 + 独立 ``HOME``/``TMPDIR``。它能防误写仓库、缓存和用户目录，但不隔离
   namespace，不能防绝对路径写宿主机。

选择顺序
--------
``auto`` 会先实际探测 ``bwrap``（不是只检查文件存在），能用就选 namespace；不能用
则按 ``allow_degraded`` 决定降级到 process 还是直接返回 ``sandbox_unavailable``。
``backend="bwrap"`` 强制高安全后端，不可用即失败；``worktree``/``copy`` 强制低安全
后端。任何情况下都不会在沙箱启动失败后退回源目录执行。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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

HIGH_LEVEL = "namespace"
LOW_LEVEL = "process"
NONE_LEVEL = "none"
FAILED_LEVEL = "failed"
SUPPORTED_BACKENDS = ("auto", "bwrap", "worktree", "copy")


class SandboxError(RuntimeError):
    """沙箱创建/收尾失败——调用方应把任务判失败，不能退回原地执行。"""


def no_isolation_info() -> Dict[str, Any]:
    """没有启用沙箱时的统一回执片段。"""
    return {
        "isolated": False,
        "backend": "none",
        "isolation_level": NONE_LEVEL,
        "host_isolated": False,
        "network_isolated": False,
        "degraded": False,
        "fallback_reason": "",
    }


def sandbox_failure_info(error: Any) -> Dict[str, Any]:
    """沙箱启动失败时的回执：失败要和主动关闭隔离（none）明确区分。"""
    info = no_isolation_info()
    info.update({
        "backend": "failed",
        "isolation_level": FAILED_LEVEL,
        "fallback_reason": str(error),
    })
    return info


def _git(root: Path, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          text=True, timeout=timeout)


def _copy_tree(source: Path, dest: Path) -> None:
    """整体复制（非 git 目录 / 显式 copy / bwrap 模式）。"""
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns(*COPY_SKIP),
                    symlinks=True, dirs_exist_ok=True)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _bwrap_exe(binary: Optional[str] = None) -> Optional[str]:
    raw = str(binary or os.environ.get("MULTI_AGENT_BWRAP") or "bwrap")
    if os.sep in raw or (os.altsep and os.altsep in raw):
        p = Path(raw)
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(raw)


def probe_bwrap(binary: Optional[str] = None, timeout: float = 8.0) -> Tuple[bool, str]:
    """实际启动一次 bwrap 探测 namespace 能力；返回 (可用, 原因)。"""
    exe = _bwrap_exe(binary)
    if not exe:
        return False, "bwrap not found"
    cmd = [
        exe, "--unshare-all", "--die-with-parent",
        "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
        "--tmpfs", "/tmp", sys.executable, "-c", "pass",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"bwrap probe timeout {timeout:g}s"
    except OSError as exc:
        return False, f"bwrap probe failed: {exc}"
    if proc.returncode == 0:
        return True, "ok"
    lines = (proc.stderr or proc.stdout or "").strip().splitlines()
    detail = lines[-1] if lines else f"exit {proc.returncode}"
    return False, f"bwrap probe failed: {detail[:240]}"


def _ro_bind_paths() -> List[Path]:
    """需要只读暴露给 namespace 的系统路径（不包含 /、用户目录和业务数据）。"""
    raw = [
        Path("/usr"), Path("/usr/local"), Path("/bin"), Path("/sbin"),
        Path("/lib"), Path("/lib64"), Path("/lib32"), Path("/libx32"),
    ]
    for p in (Path(sys.prefix), Path(sys.base_prefix)):
        if p.is_absolute():
            raw.append(p)

    selected: List[Path] = []
    seen = set()
    for p in raw:
        if not p.exists():
            continue
        key = str(p)
        if key in seen:
            continue
        # /usr/local 通常已被 /usr 包含；只有它是独立挂载点时才单独再挂一次。
        if any(p != q and _within(p, q) and not os.path.ismount(str(p))
               for q in selected):
            continue
        seen.add(key)
        selected.append(p)

    try:
        exe_res = Path(sys.executable).resolve()
        covered = any(_within(exe_res, p.resolve()) for p in selected)
        if not covered:
            for p in (Path(sys.prefix), Path(sys.base_prefix),
                      Path(sys.executable).parent):
                if p.is_absolute() and p.exists() and str(p) not in seen:
                    selected.append(p)
                    seen.add(str(p))
                    break
    except OSError:
        pass
    return selected


def _write_etc(root: Path, *, network: bool) -> None:
    """生成最小 /etc，避免把宿主机用户库和配置暴露给测试进程。"""
    etc = root / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    uid, gid = os.getuid(), os.getgid()
    raw_user = str(os.environ.get("USER") or ("root" if uid == 0 else "sandbox"))
    user = "".join(ch for ch in raw_user if ch.isalnum() or ch in "-_")[:32] or "sandbox"
    group = "root" if gid == 0 else "sandbox"
    (etc / "passwd").write_text(
        f"{user}:x:{uid}:{gid}:Sandbox:/sandbox/home:/bin/sh\n", encoding="utf-8")
    (etc / "group").write_text(f"{group}:x:{gid}:\n", encoding="utf-8")
    (etc / "hosts").write_text("127.0.0.1 localhost\n::1 localhost\n", encoding="utf-8")
    (etc / "nsswitch.conf").write_text(
        "passwd: files\ngroup: files\nhosts: files\n", encoding="utf-8")
    for src, name in ((Path("/etc/ld.so.cache"), "ld.so.cache"),
                      (Path("/etc/localtime"), "localtime")):
        if src.is_file():
            try:
                shutil.copy2(src, etc / name)
            except OSError:
                pass
    (etc / "ssl" / "certs").mkdir(parents=True, exist_ok=True)
    if network and Path("/etc/resolv.conf").is_file():
        try:
            shutil.copy2("/etc/resolv.conf", etc / "resolv.conf")
        except OSError:
            pass


class Sandbox:
    """一个任务的隔离执行环境（用 with 语句最省心）。"""

    def __init__(self, source: Path, *, name: str = "task", base: Optional[Path] = None,
                 copy: str = "auto", env_extra: Optional[Dict[str, str]] = None,
                 backend: str = "auto", allow_degraded: bool = True,
                 network: bool = False, bwrap_bin: Optional[str] = None) -> None:
        self.source = Path(source).resolve()
        self.name = "".join(ch if ch.isalnum() or ch in "-_" else "-"
                            for ch in str(name))[:40] or "task"
        self.base = Path(base) if base else Path(
            os.environ.get("MULTI_AGENT_SANDBOX_DIR")
            or Path(tempfile.gettempdir()) / "multi_agent_sandbox")
        self.copy = copy if copy in ("auto", "copy") else "auto"
        self.env_extra = {str(k): str(v) for k, v in (env_extra or {}).items()}
        requested = str(backend or "auto")
        if requested not in SUPPORTED_BACKENDS:
            raise SandboxError(
                f"unsupported sandbox backend: {requested} "
                f"(supported: {', '.join(SUPPORTED_BACKENDS)}; "
                "container backends not implemented)")
        self.requested_backend = requested
        self.allow_degraded = bool(allow_degraded)
        self.network = bool(network)
        self.bwrap_bin = bwrap_bin
        self.root: Optional[Path] = None
        self.repo: Optional[Path] = None
        self._backend = ""
        self._level = NONE_LEVEL
        self._host_isolated = False
        self._network_isolated = False
        self._degraded = False
        self._fallback_reason = ""
        self._dirty = False
        self._git_source = (self.source / ".git").exists()
        self._ro_paths: List[Path] = []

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
        try:
            self._backend = self._select_backend()
            for sub in ("home", "tmp", "data"):
                (root / sub).mkdir(parents=True, exist_ok=True)
            if self._backend == "bwrap":
                _write_etc(root, network=self.network)
                self._ro_paths = _ro_bind_paths()
            self._materialize(root / "repo")
        except Exception:
            self.close()
            raise
        return self

    def _select_backend(self) -> str:
        req = self.requested_backend
        if req in ("auto", "bwrap"):
            ok, reason = probe_bwrap(self.bwrap_bin)
            if ok:
                self.bwrap_bin = _bwrap_exe(self.bwrap_bin) or self.bwrap_bin or "bwrap"
                self._level = HIGH_LEVEL
                self._host_isolated = True
                self._network_isolated = not self.network
                return "bwrap"
            if req == "bwrap" or not self.allow_degraded:
                raise SandboxError(f"bwrap unavailable: {reason}")
            self._degraded = True
            self._fallback_reason = reason
        self._level = LOW_LEVEL
        self._host_isolated = False
        self._network_isolated = False
        if req == "copy" or self.copy == "copy":
            return "copy"
        if self._git_source:
            return "worktree"
        return "copy"

    def _materialize(self, dest: Path) -> None:
        if self._backend == "bwrap":
            self._copy_source(dest)
        elif self._backend == "worktree":
            self.repo = self._worktree(dest)
        else:
            self._copy_source(dest)
        if self.repo is None or not self.repo.is_dir():
            raise SandboxError(f"副本目录未生成：{dest}")

    def _copy_source(self, dest: Path) -> None:
        _copy_tree(self.source, dest)
        self.repo = dest
        if self._git_source:
            status = _git(self.source, "status", "--porcelain")
            if status.returncode == 0 and status.stdout.strip():
                self._dirty = True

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
        if self._backend == "bwrap":
            base = Path("/sandbox")
            repo = base / "repo"
        else:
            base = self.root
            repo = self.path
        home, tmp = base / "home", base / "tmp"
        env: Dict[str, str] = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["HOME"] = str(home)
        env["TMPDIR"] = env["TMP"] = env["TEMP"] = str(tmp)
        env["XDG_CACHE_HOME"] = str(home / ".cache")
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["XDG_DATA_HOME"] = str(home / ".local" / "share")
        env["XDG_STATE_HOME"] = str(home / ".local" / "state")
        env["PYTHONPATH"] = str(repo)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        for key, value in self.env_extra.items():
            env[key] = value.replace(SANDBOX_PLACEHOLDER, str(base))
        env.update({str(k): str(v) for k, v in (extra or {}).items()})
        return env

    def _inside_cwd(self, cwd: Optional[Path]) -> str:
        if cwd is None:
            return "/sandbox/repo"
        p = Path(cwd)
        if not p.is_absolute():
            p = self.path / p
        try:
            rel = p.resolve().relative_to(self.path.resolve())
        except (OSError, ValueError) as exc:
            raise SandboxError(f"cwd outside sandbox: {cwd}") from exc
        rel_s = rel.as_posix()
        return "/sandbox/repo" if rel_s in ("", ".") else f"/sandbox/repo/{rel_s}"

    def _bwrap_argv(self, cmd: Sequence[str], inside_cwd: str) -> List[str]:
        if self.root is None:
            raise SandboxError("沙箱尚未 prepare()")
        argv = [self.bwrap_bin or "bwrap",
                "--die-with-parent", "--new-session", "--unshare-all"]
        if self.network:
            argv.append("--share-net")
        argv += ["--chdir", inside_cwd]
        for path in self._ro_paths:
            argv += ["--ro-bind", str(path), str(path)]
        argv += ["--ro-bind", str(self.root / "etc"), "/etc"]
        if Path("/etc/ssl/certs").is_dir():
            argv += ["--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs"]
        argv += [
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--tmpfs", "/run",
            "--bind", str(self.root), "/sandbox",
            "--",
            *[str(x) for x in cmd],
        ]
        return argv

    def run(self, cmd: Sequence[str], *, timeout: float = 900.0,
            cwd: Optional[Path] = None,
            extra_env: Optional[Dict[str, str]] = None
            ) -> subprocess.CompletedProcess:
        if self._backend == "bwrap":
            argv = self._bwrap_argv(cmd, self._inside_cwd(cwd))
            return subprocess.run(argv, env=self.env(extra_env), capture_output=True,
                                  text=True, timeout=timeout)
        return subprocess.run([str(x) for x in cmd], cwd=str(cwd or self.path),
                              env=self.env(extra_env), capture_output=True,
                              text=True, timeout=timeout)

    def info(self) -> Dict[str, Any]:
        return {
            "isolated": bool(self._backend),
            "backend": self._backend,
            "isolation_level": self._level,
            "host_isolated": self._host_isolated,
            "network_isolated": self._network_isolated,
            "degraded": self._degraded,
            "fallback_reason": self._fallback_reason,
            "root": str(self.root) if self.root else "",
            "dirty": self._dirty,
        }


def sandbox_config(rules: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从项目规则里取 sandbox 段，缺省即「开启 + auto 优先 namespace」。"""
    conf = (rules or {}).get("sandbox") or {}
    if not isinstance(conf, dict):
        return {}
    return conf


def _sandbox_kwargs(conf: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "copy": str(conf.get("copy") or "auto"),
        "env_extra": conf.get("env"),
        "backend": str(conf.get("backend") or "auto"),
        "allow_degraded": bool(conf.get("allow_degraded", True)),
        "network": bool(conf.get("network", False)),
    }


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
            return {"ok": False, "code": None, "out": "",
                    "isolation": no_isolation_info(),
                    "error": f"exec_failed: {exc}"}
        out = (proc.stdout or "") + (proc.stderr or "")
        return {"ok": proc.returncode == 0, "code": proc.returncode, "out": out,
                "stdout": proc.stdout or "", "stderr": proc.stderr or "",
                "isolation": no_isolation_info()}
    box: Optional[Sandbox] = None
    try:
        box = Sandbox(source, name=name, **_sandbox_kwargs(conf))
        with box:
            proc = box.run(cmd, timeout=timeout)
            return {"ok": proc.returncode == 0, "code": proc.returncode,
                    "out": (proc.stdout or "") + (proc.stderr or ""),
                    "stdout": proc.stdout or "", "stderr": proc.stderr or "",
                    "isolation": box.info()}
    except SandboxError as exc:
        info = sandbox_failure_info(exc)
        return {"ok": False, "code": None, "out": "", "isolation": info,
                "error": f"sandbox_failed: {exc}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": None, "out": "",
                "isolation": box.info() if box is not None else no_isolation_info(),
                "error": f"timeout {timeout:g}s"}
    except OSError as exc:
        return {"ok": False, "code": None, "out": "",
                "isolation": box.info() if box is not None else no_isolation_info(),
                "error": f"exec_failed: {exc}"}
