"""shell 执行能力：默认只读、白名单约束、目录约束、超时截断、可审计。

三条硬边界，缺一不可：
1. **只读**：allowlist 里只放真正不落盘的查询命令；`sed`/`awk` 这类能写文件、
   能执行外部程序的脚本引擎不进名单（要统计就用 cut/sort/uniq/wc，复杂逻辑
   写成专用技能）。`sort -o`、`find -exec/-fprint`、`date -s`、`rg --pre`
   等写/执行型参数单独拒。
2. **目录**：不只校验 `cwd`，**参数里的路径也要校验**。绝对路径、`..` 穿越、
   指向目录外的软链接都按真实路径判断（`resolve()` 后再看是否在
   `MULTI_AGENT_SHELL_ROOTS` 之下）。`cat /etc/passwd`、`grep -f /etc/passwd`
   都过不去。
3. **不做字符串拼接**：argv 用 shlex 拆开直接 exec，`shell=True` 一律不用；
   独立连接符 `;` `&&` `||` `>` `<` 与命令替换反引号 / `$(` 直接拒。

SSH 是**可选**能力，不是默认开：host 必须在 `MULTI_AGENT_SSH_HOSTS`
（逗号分隔，支持 `10.0.0.*` 通配）里，远端可读目录必须在
`MULTI_AGENT_SSH_ROOTS`（冒号分隔）里；两样缺一直接拒，不尝试连接。
远端命令由本模块按 argv 用 `shlex.quote` 重新拼成一条字符串再交给 ssh——
这样参数里的 `;`/`|` 不会在远端被当成 shell 运算符；命令固定先 `cd` 到
第一个远端根目录，相对路径不会跑到根目录之外。
"""
from __future__ import annotations

import fnmatch
import os
import posixpath
import shlex
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

#: 角色表：Agent 注册时按这个挂 capability/action
ROLE_ACTIONS: Dict[str, List[str]] = {"shell": ["run", "ssh"]}
ROLE_DESCRIPTION = ("只读命令执行：目录限定 + 参数路径校验、超时截断、可审计；"
                    "SSH 需主机与远端可读目录双白名单")

#: 默认放行的只读命令。刻意不含 awk/sed：脚本引擎能写文件（`print > f`、
#: `w`/`W`）或执行外部命令（`system()`、`s///e`），只靠参数黑名单挡不干净。
ALLOW = {
    "grep", "rg", "find", "ls", "head", "tail", "wc", "cut", "sort", "uniq",
    "jq", "cat", "stat", "du", "file", "echo", "printf", "date", "tr",
    "basename", "dirname", "md5sum", "sha256sum", "diff",
}

#: 明确拒绝（即便有人手动加进 allow_extra 也不放行）
DENY = {
    "rm", "mv", "cp", "chmod", "chown", "chgrp", "ln", "dd", "mkfs", "mount",
    "umount", "sudo", "su", "doas", "kill", "pkill", "killall", "shutdown",
    "reboot", "curl", "wget", "nc", "ncat", "telnet", "scp", "rsync", "sftp",
    "ssh", "python", "python3", "perl", "ruby", "node", "bash", "sh", "zsh",
    "eval", "exec", "systemctl", "service", "crontab", "useradd", "passwd",
    "iptables", "nft", "tee", "xargs", "awk", "sed", "gawk", "mawk",
}

#: 命令替换特征（没有 shell 时只是普通字符，仍按注入拒绝，避免调用方误以为会展开）
INJECT = ("`", "$(")

#: 会写文件 / 执行外部程序 / 打穿目录的参数
#: 短选项按前缀匹配（`-oFILE`、`-o FILE`、`-i.bak` 都算），长选项按
#: `--opt` / `--opt=value` 精确匹配。
WRITE_OPTS: Dict[str, Tuple[str, ...]] = {
    "sort": ("-o", "--output", "--compress-program", "-T", "--temporary-directory"),
    "rg": ("--pre", "--pre-glob", "-z", "--search-zip"),
    "find": ("-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint",
             "-fprint0", "-fprintf", "-fls", "-files0-from", "-follow",
             "-L", "-H"),
    "date": ("-s", "--set"),
    "file": ("-C", "--compile"),
    "diff": ("-o", "--output"),
    "du": ("--files0-from",),
    "grep": ("-R", "--dereference-recursive"),
    "cut": ("-o",),
}

#: 这些命令的第一个位置参数不是路径，而是模式/过滤表达式
_PATTERN_FIRST = {"grep", "rg"}
_FILTER_FIRST = {"jq"}
#: 这些命令完全不碰文件系统，位置参数只是字符串
_NO_PATH_OPERANDS = {"echo", "printf", "date", "tr", "basename", "dirname"}
#: 提供“模式”的选项；一旦出现，第一个位置参数就是文件而不是模式
_PATTERN_OPTS: Dict[str, Tuple[str, ...]] = {
    "grep": ("-e", "--regexp", "-f", "--file"),
    "rg": ("-e", "--regexp", "-f", "--file"),
    "jq": ("-f", "--from-file"),
}

SSH_HOSTS_ENV = "MULTI_AGENT_SSH_HOSTS"
SSH_ROOTS_ENV = "MULTI_AGENT_SSH_ROOTS"
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5")


def role_manifest() -> List[Dict[str, Any]]:
    """给 Agent/manifest 用的角色声明。"""
    return [{"name": name, "actions": list(actions),
             "description": ROLE_DESCRIPTION}
            for name, actions in ROLE_ACTIONS.items()]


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


def _ssh_hosts() -> List[str]:
    return [p.strip() for p in (os.environ.get(SSH_HOSTS_ENV) or "").split(",") if p.strip()]


def _ssh_roots() -> List[str]:
    raw = os.environ.get(SSH_ROOTS_ENV) or ""
    return [p.strip() for p in raw.split(os.pathsep) if p.strip()]


def _is_short(opt: str) -> bool:
    return opt.startswith("-") and not opt.startswith("--")


def _opt_seen(arg: str, opt: str) -> bool:
    """``arg`` 是否就是这个选项（含短选项附带值、长选项 ``=value`` 形式）。"""
    if arg == opt:
        return True
    if _is_short(opt):
        return arg.startswith(opt)
    return arg.startswith(opt + "=")


def _forbidden_opt(name: str, arg: str) -> Optional[str]:
    for opt in WRITE_OPTS.get(name, ()):
        if _opt_seen(arg, opt):
            return opt
    return None


def _check(argv: Sequence[str], allow_extra: Sequence[str] = ()) -> Tuple[bool, str]:
    """命令是否放行（只管命令与参数形态，路径校验在 `_validate_paths`）。"""
    if not argv:
        return False, "空命令"
    name = Path(argv[0]).name
    if name in DENY:
        return False, f"命令 {name} 在拒绝名单（写操作/提权/远程/脚本引擎）"
    if name not in ALLOW and name not in set(allow_extra):
        return False, f"命令 {name} 不在白名单"
    for a in argv[1:]:
        if a in (";", "&&", "||", ">", "<", ">>", "|"):
            return False, f"参数含 shell 连接符: {a!r}"
        if any(t in a for t in INJECT):
            return False, f"参数含命令替换: {a!r}"
        bad = _forbidden_opt(name, a)
        if bad:
            return False, f"{name} 的 {bad} 不允许（会写文件/执行外部命令）"
    return True, ""


def _option_path_values(arg: str) -> List[str]:
    """从单个 argv 里取出可能内嵌的路径（`--opt=VAL`、`-fVAL`）。"""
    if arg.startswith("--"):
        if "=" in arg:
            return [arg.split("=", 1)[1]]
        return []
    if arg.startswith("-") and arg != "-":
        out: List[str] = []
        if "=" in arg:
            out.append(arg.split("=", 1)[1])
        slash = arg.find("/")
        if slash > 1:            # -f/etc/passwd、-I/usr/include
            out.append(arg[slash:])
        return out
    return []


def _iter_path_args(name: str, args: Sequence[str]) -> Iterator[str]:
    """按命令语义找出需要做目录校验的参数（跳过模式/过滤表达式与纯字符串）。"""
    if name in _NO_PATH_OPERANDS:
        for a in args:
            yield from _option_path_values(a)
        return

    pattern_opts = _PATTERN_OPTS.get(name, ())
    has_pattern_source = any(
        any(_opt_seen(a, o) for o in pattern_opts) for a in args)

    skip = 0
    seen_pos = 0
    for a in args:
        if skip:
            skip -= 1
            continue
        if a == "--":
            continue
        if a.startswith("-") and a != "-":
            if name in ("grep", "rg") and _opt_seen(a, "-e") and a != "-e":
                continue                     # -ePATTERN 附带的是模式
            if a in ("-e", "--regexp"):
                skip = 1                     # 下一个 token 是模式
                continue
            if a.startswith("--regexp="):
                continue
            if a.startswith("--file="):
                yield a.split("=", 1)[1]     # -f 模式文件本身要按路径校验
                continue
            if name == "jq" and a in ("--arg", "--argjson"):
                skip = 2                     # --arg name value：都不是路径
                continue
            yield from _option_path_values(a)
            continue
        seen_pos += 1
        first = seen_pos == 1
        # 只有没显式给模式源（-e/-f）时，第一个位置参数才是模式/过滤器；
        # `grep -f /etc/passwd` 的 /etc/passwd 会作为位置参数走路径校验。
        if first and not has_pattern_source and (
                name in _PATTERN_FIRST or name in _FILTER_FIRST):
            continue
        yield a


def _validate_local(raw: str, cwd: Path, roots: Sequence[Path]) -> Optional[str]:
    if not raw or raw == "-" or any(c in raw for c in "<>"):
        return None                          # 重定向不是 shell，交回原样参数即可
    p = Path(raw).expanduser()
    try:
        target = (p if p.is_absolute() else cwd / p).resolve()
    except (OSError, RuntimeError):
        target = (p if p.is_absolute() else cwd / p).absolute()
    if _under_roots(target, roots):
        return None
    return f"参数路径不在允许目录内: {raw!r}（解析为 {target}）"


def _validate_remote(raw: str, base: str, roots: Sequence[str]) -> Optional[str]:
    if not raw or raw == "-" or any(c in raw for c in "<>"):
        return None
    norm = posixpath.normpath(raw if posixpath.isabs(raw)
                              else posixpath.join(base, raw))
    for r in roots:
        rn = posixpath.normpath(r)
        if norm == rn or norm.startswith(rn.rstrip("/") + "/"):
            return None
    return f"远端参数路径不在允许目录内: {raw!r}（解析为 {norm}）"


def _validate_paths(name: str, args: Sequence[str], *, base: Path,
                    roots: Sequence[Path]) -> Optional[str]:
    for raw in _iter_path_args(name, args):
        why = _validate_local(raw, base, roots)
        if why:
            return why
    return None


def _validate_remote_paths(name: str, args: Sequence[str], *,
                           base: str, roots: Sequence[str]) -> Optional[str]:
    for raw in _iter_path_args(name, args):
        why = _validate_remote(raw, base, roots)
        if why:
            return why
    return None


def _child_env(work: Path) -> Dict[str, str]:
    """给子进程一个最小环境：不把 token/密钥通过 env 泄漏给 `jq env` 之类。"""
    env: Dict[str, str] = {}
    for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = str(work)
    return env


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

    roots = _roots()
    try:
        work = Path(cwd).expanduser().resolve() if cwd else roots[0]
    except (OSError, RuntimeError):
        work = Path(cwd).expanduser().absolute() if cwd else roots[0]
    if not work.exists() or not work.is_dir():
        return _envelope(False, error=f"cwd 不存在或不是目录: {work}")
    if not _under_roots(work, roots):
        return _envelope(False, error=f"cwd 不在允许目录内: {work}（roots={roots}）")

    for p in parts:
        ok, why = _check(p, allow_extra)
        if not ok:
            return _envelope(False, blocked=why, cmd=cmd)
        why = _validate_paths(Path(p[0]).name, p[1:], base=work, roots=roots)
        if why:
            return _envelope(False, blocked=why, cmd=cmd)

    try:
        timeout = max(1.0, min(float(timeout), 300.0))
        max_bytes = max(1, min(int(max_bytes), 1_048_576))
    except (TypeError, ValueError):
        return _envelope(False, error="timeout/max_bytes 参数非法")

    t0 = time.time()
    env = _child_env(work)
    try:
        if len(parts) == 1:
            p1 = subprocess.run(parts[0], cwd=str(work), capture_output=True,
                                text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, env=env,
                                stdin=subprocess.DEVNULL)
            out, err, rc = p1.stdout, p1.stderr, p1.returncode
        else:
            # 上游 stderr 落临时文件，避免管道塞满导致死锁；不用 shell。
            with tempfile.TemporaryFile() as errf:
                a = subprocess.Popen(parts[0], cwd=str(work), env=env,
                                     stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=errf)
                b = subprocess.run(parts[1], cwd=str(work), env=env,
                                   stdin=a.stdout, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=timeout)
                a.stdout.close()
                try:
                    a.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    a.kill()
                    a.wait(timeout=2)
                errf.seek(0)
                up_err = errf.read().decode("utf-8", errors="replace")
            out = b.stdout
            err = up_err + (b.stderr or "")
            rc = b.returncode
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


def ssh_run(host: str, cmd: str, *, timeout: float = 30,
            max_bytes: int = 65536, allow_extra: Sequence[str] = ()) -> Dict[str, Any]:
    """到白名单主机上跑同一条只读命令；主机/远端目录未配置一律拒，不尝试连接。"""
    pats = _ssh_hosts()
    if not pats:
        return _envelope(False, error=f"SSH 未启用：{SSH_HOSTS_ENV} 为空")
    if not host or host.startswith("-") or any(c in host for c in " \t\r\n/;|&"):
        return _envelope(False, error=f"host 非法: {host!r}")
    if not any(fnmatch.fnmatch(host, p) for p in pats):
        return _envelope(False, error=f"host {host} 不在白名单 {pats}")
    try:
        argv = shlex.split(cmd)
    except ValueError as e:
        return _envelope(False, error=f"命令无法解析: {e}")
    ok, why = _check(argv, allow_extra)
    if not ok:
        return _envelope(False, blocked=why, cmd=cmd)
    roots = _ssh_roots()
    if not roots:
        return _envelope(False, error=f"SSH 未配置远端可读目录：{SSH_ROOTS_ENV} 为空")
    why = _validate_remote_paths(Path(argv[0]).name, argv[1:],
                                 base=roots[0], roots=roots)
    if why:
        return _envelope(False, blocked=why, cmd=cmd)

    # ssh 会把参数拼成一条命令交给远端 shell，所以这里自己先 quote；
    # `--` 必须在 host 之前，否则会被当成远端命令的一部分。
    remote = ("cd " + shlex.quote(roots[0]) + " && "
              + " ".join(shlex.quote(x) for x in argv))
    full = ["ssh", *SSH_OPTS, "--", host, remote]
    try:
        timeout = max(1.0, min(float(timeout), 300.0))
        max_bytes = max(1, min(int(max_bytes), 1_048_576))
    except (TypeError, ValueError):
        return _envelope(False, error="timeout/max_bytes 参数非法")

    t0 = time.time()
    try:
        p = subprocess.run(full, capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL)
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
