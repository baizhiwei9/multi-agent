"""shell 执行能力：默认只读、白名单约束、超时截断、可审计。

两条硬边界，缺一不可：
1. **默认只读**：只有 allowlist 里的命令能跑（grep/rg/find/wc/awk/jq…）；
   写操作（rm/mv/cp/chmod/dd）与提权（sudo/su）不在名单就拒。
2. **不做字符串拼接**：argv 用 shlex 拆开直接 exec，`shell=True` 一律不用，
   注入面为零；参数里出现 `;` `&&` `||` `>` `<` `` ` `` `$(` 直接拒。

SSH 是**可选**能力，不是默认开：host 必须在 `MULTI_AGENT_SSH_HOSTS`
（逗号分隔，支持 `10.0.0.*` 通配）里；连接固定用 BatchMode（禁交互密码）、
不许传 `-L/-R/-D/-o ProxyCommand`，避免被当成隧道用。
"""
from __future__ import annotations

import fnmatch
import os
import shlex
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 默认放行的只读命令
ALLOW = {
    "grep", "rg", "find", "ls", "head", "tail", "wc", "awk", "sed", "cut",
    "sort", "uniq", "jq", "cat", "stat", "du", "file", "echo", "printf",
    "date", "tr", "basename", "dirname", "md5sum", "sha256sum", "diff",
}

#: 明确拒绝（即便有人手动加进 allow_extra 也不放行）
DENY = {
    "rm", "mv", "cp", "chmod", "chown", "chgrp", "ln", "dd", "mkfs", "mount",
    "umount", "sudo", "su", "doas", "kill", "pkill", "killall", "shutdown",
    "reboot", "curl", "wget", "nc", "ncat", "telnet", "scp", "rsync", "sftp",
    "ssh", "python", "python3", "perl", "ruby", "node", "bash", "sh", "zsh",
    "eval", "exec", "systemctl", "service", "crontab", "useradd", "passwd",
    "iptables", "nft", "tee", "xargs",
}

#: 命令替换特征（awk/sed 脚本里也会出现，需按命令区分处理）
INJECT = ("`", "$(")

#: 个别命令的危险用法
BAD_FLAGS = {
    "sed": ("-i", "--in-place"),
    "find": ("-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint"),
    "cut": ("-o",),
}


def _roots() -> List[Path]:
    raw = os.environ.get("MULTI_AGENT_SHELL_ROOTS") or os.getcwd()
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def _under_roots(path: Path, roots: Sequence[Path]) -> bool:
    for r in roots:
        try:
            path.relative_to(r)
            return True
        except ValueError:
            continue
    return False


def _check(argv: Sequence[str], allow_extra: Sequence[str] = ()) -> Tuple[bool, str]:
    """命令是否放行。返回 `(ok, 原因)`。"""
    if not argv:
        return False, "空命令"
    name = Path(argv[0]).name
    if name in DENY:
        return False, f"命令 {name} 在拒绝名单（写操作/提权/远程）"
    if name not in ALLOW and name not in set(allow_extra):
        return False, f"命令 {name} 不在白名单"
    script_like = name in ("awk", "sed")   # 这两条命令的脚本内部允许分号
    for a in argv[1:]:
        if a in (";", "&&", "||", ">", "<", ">>"):
            return False, f"参数含 shell 连接符: {a!r}"
        if any(t in a for t in INJECT):
            return False, f"参数含命令替换: {a!r}"
        if ";" in a and not script_like:
            return False, f"参数含注入特征: {a!r}"
    for flag in BAD_FLAGS.get(name, ()):
        if flag in argv[1:]:
            return False, f"{name} 的 {flag} 不允许（会写文件/执行外部命令）"
    if name == "awk":
        joined = " ".join(argv[1:])
        if "system(" in joined or "| getline" in joined:
            return False, "awk 的 system()/getline 不允许"
    return True, ""


def _truncate(text: str, max_bytes: int) -> Tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    half = max_bytes // 2
    head = raw[:half].decode("utf-8", errors="replace")
    tail = raw[-half:].decode("utf-8", errors="replace")
    return f"{head}\n...[truncated {len(raw) - max_bytes} bytes]...\n{tail}", True


def _envelope(ok: bool, **kw: Any) -> Dict[str, Any]:
    base = {"metrics": {}, "missing": [], "source": "local-shell",
            "asof": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "window": "", "ok": ok}
    base.update(kw)
    return base


def run(cmd: str, *, cwd: Optional[str] = None, timeout: float = 30,
        max_bytes: int = 65536, allow_extra: Sequence[str] = ()) -> Dict[str, Any]:
    """在允许的目录内跑一条只读命令（可选两段管道）。"""
    try:
        argv = shlex.split(cmd)
    except ValueError as e:
        return _envelope(False, error=f"命令无法解析: {e}")
    parts: List[List[str]] = [[]]
    for tok in argv:
        if tok == "|":
            parts.append([])
        else:
            parts[-1].append(tok)
    if len(parts) > 2:
        return _envelope(False, error="管道最多两段")
    for p in parts:
        ok, why = _check(p, allow_extra)
        if not ok:
            return _envelope(False, blocked=why, cmd=cmd)

    roots = _roots()
    work = Path(cwd).expanduser().resolve() if cwd else roots[0]
    if not work.exists():
        return _envelope(False, error=f"cwd 不存在: {work}")
    if not _under_roots(work, roots):
        return _envelope(False, error=f"cwd 不在允许目录内: {work}（roots={roots}）")

    t0 = time.time()
    try:
        if len(parts) == 1:
            p1 = subprocess.run(parts[0], cwd=str(work), capture_output=True,
                                text=True, timeout=timeout)
            out, err, rc = p1.stdout, p1.stderr, p1.returncode
        else:
            a = subprocess.Popen(parts[0], cwd=str(work), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
            b = subprocess.run(parts[1], cwd=str(work), stdin=a.stdout,
                               capture_output=True, text=True, timeout=timeout)
            a.stdout.close()
            out, err, rc = b.stdout, b.stderr, b.returncode
            a.wait(timeout=2)
    except subprocess.TimeoutExpired:
        return _envelope(False, timed_out=True, cmd=cmd,
                         error=f"超时（{timeout}s）")
    except (FileNotFoundError, PermissionError, OSError) as e:
        return _envelope(False, error=f"{type(e).__name__}: {e}")

    out_t, t1 = _truncate(out or "", max_bytes)
    err_t, t2 = _truncate(err or "", max_bytes)
    now = datetime.now()
    return _envelope(True, metrics={
        "rc": rc, "duration_ms": int((time.time() - t0) * 1000),
        "stdout_bytes": len((out or "").encode("utf-8")), "truncated": bool(t1 or t2)},
        stdout=out_t, stderr=err_t, cmd=cmd, cwd=str(work),
        asof=now.strftime("%Y-%m-%d %H:%M:%S"))


def _ssh_hosts() -> List[str]:
    return [p.strip() for p in (os.environ.get("MULTI_AGENT_SSH_HOSTS") or "").split(",") if p.strip()]


def ssh_run(host: str, cmd: str, *, timeout: float = 30,
            max_bytes: int = 65536, allow_extra: Sequence[str] = ()) -> Dict[str, Any]:
    """到白名单主机上跑同一条只读命令；未配置/未放行一律拒，不尝试连接。"""
    pats = _ssh_hosts()
    if not pats:
        return _envelope(False, error="SSH 未启用：MULTI_AGENT_SSH_HOSTS 为空")
    if not any(fnmatch.fnmatch(host, p) for p in pats):
        return _envelope(False, error=f"host {host} 不在白名单 {pats}")
    try:
        argv = shlex.split(cmd)
    except ValueError as e:
        return _envelope(False, error=f"命令无法解析: {e}")
    ok, why = _check(argv, allow_extra)
    if not ok:
        return _envelope(False, blocked=why, cmd=cmd)
    full = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5",
            host, "--"] + argv
    t0 = time.time()
    try:
        p = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return _envelope(False, timed_out=True, cmd=cmd, error=f"SSH 超时（{timeout}s）")
    except (FileNotFoundError, OSError) as e:
        return _envelope(False, error=f"{type(e).__name__}: {e}")
    out_t, t1 = _truncate(p.stdout or "", max_bytes)
    err_t, t2 = _truncate(p.stderr or "", max_bytes)
    return _envelope(True, source=f"ssh:{host}", metrics={
        "rc": p.returncode, "duration_ms": int((time.time() - t0) * 1000),
        "stdout_bytes": len((p.stdout or "").encode("utf-8")), "truncated": bool(t1 or t2)},
        stdout=out_t, stderr=err_t, cmd=cmd,
        asof=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def register(runtime: Any) -> None:
    runtime.add_handler("shell", "run", lambda p, c: run(**{k: v for k, v in (p or {}).items()
                                                           if k in {"cmd", "cwd", "timeout",
                                                                    "max_bytes", "allow_extra"}}))
    runtime.add_handler("shell", "ssh", lambda p, c: ssh_run(**{k: v for k, v in (p or {}).items()
                                                              if k in {"host", "cmd", "timeout",
                                                                       "max_bytes", "allow_extra"}}))