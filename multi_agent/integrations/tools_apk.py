"""APK / Android 开发的动作集：环境自检、构建、安装、截图、日志、签名。

框架原来对 APK 是**零覆盖**（`grep android|gradle|apk` 在 `multi_agent/` 里零命中），
这个模块补上最小闭环，全部走 shell=False + 白名单：

    check       探测 java / gradle / 项目内 gradlew / adb / ANDROID_HOME / keystore
    build       调**项目内** gradlew 构建（task 白名单），返回 exit_code 与扫出的 apk
    install     adb install -r <apk>
    screenshot  adb exec-out screencap -p 抓真机/模拟器画面
    logcat      adb logcat -d -t N（可按包名过滤）
    sign        apksigner 签名（需要 keystore 参数，缺就不签）

三条硬边界：

1. **只跑项目内的 gradlew**：不跑系统 `gradle`、不跑任意命令，避免"构建脚本"变成
   任意执行入口；
2. **任务名白名单**：只允许 `assemble*` / `bundle*` / `test*` / `clean`，其余直接拒；
3. **缺 adb/gradle 就说缺**：`check` 给 missing 清单，`build` 返回
   `missing` 而不是假装成功，也不返回不存在的 apk 路径。

`build` 成功与否只看 gradlew 退出码 + 产物是否存在，不看日志里有没有 "BUILD SUCCESSFUL"。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

try:  # 包内运行
    from .runner import (ALLOW_ENV, DEFAULT_TIMEOUT, MAX_OUTPUT_BYTES, Denied,
                         _is_allowed, _tail)
except ImportError:  # 直接运行
    from runner import (ALLOW_ENV, DEFAULT_TIMEOUT, MAX_OUTPUT_BYTES,  # type: ignore
                        Denied, _is_allowed, _tail)

_TASK_RE = re.compile(r"^(assemble|bundle|test|clean)[\w:.\-]*$")
_BUILD_TIMEOUT = 1800.0
_LOCK = threading.RLock()

#: gradlew 只放行「不改变执行面」的选项。不是黑名单：没列出的参数一律拒，
#: 免得 `-p/--project-dir`、`-I/--init-script`、`--include-build`、`-D…` 这些
#: 能把构建挪出白名单或加载任意脚本的参数漏进来。
_GRADLE_FLAG_RE = re.compile(
    r"^(?:--offline|--no-daemon|--daemon|--parallel|--no-parallel|--build-cache|--no-build-cache|"
    r"--stacktrace|--full-stacktrace|--info|--debug|--quiet|-q|--warn|--no-warn|"
    r"--continue|--no-continue|--refresh-dependencies|--rerun-tasks|"
    r"--configuration-cache|--no-configuration-cache|"
    r"--console=(?:plain|rich|auto|verbose)|--warning-mode=(?:all|fail|summary|none)|"
    r"--max-workers=\d+)$"
)
#: env 只放行 SDK / JDK 的位置键；GRADLE_OPTS、JAVA_TOOL_OPTIONS 等可注入执行面的键不放。
_ENV_KEY_RE = re.compile(r"^(?:ANDROID_[A-Z0-9_]+|JAVA_HOME)$")


# --------------------------------------------------------------------- 环境自检
def _which_all(names: Sequence[str]) -> Dict[str, Optional[str]]:
    return {name: shutil.which(name) for name in names}


def check(project: Optional[str] = None) -> Dict[str, Any]:
    """探测 APK 工具链。缺什么写什么，不猜。"""
    found = _which_all(["java", "gradle", "adb", "apksigner", "sdkmanager"])
    out: Dict[str, Any] = {"ok": True, "found": {}, "missing": [], "notes": []}

    for name, path in found.items():
        if path:
            out["found"][name] = path
        else:
            out["missing"].append(name)

    android_home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    out["ANDROID_HOME"] = android_home
    if not android_home:
        out["notes"].append("未设 ANDROID_HOME / ANDROID_SDK_ROOT（adb/sdkmanager 可能仍可用）")

    if project:
        root = _resolve_project(project)
        gradlew = _gradlew_path(root)
        out["project"] = str(root)
        if gradlew and gradlew.exists():
            out["found"]["gradlew"] = str(gradlew)
            if not os.access(gradlew, os.X_OK):
                out["notes"].append(f"gradlew 存在但不可执行：{gradlew}")
        else:
            out["missing"].append("gradlew")

    # java 在但 gradle/gradlew 都不在 → 只能读代码，不能构建
    can_build = bool(out["found"].get("gradlew")) or bool(out["found"].get("gradle"))
    out["can_build"] = can_build
    out["can_install"] = bool(out["found"].get("adb"))
    if not can_build:
        out["ok"] = False
    return out


def _resolve_project(project: str) -> Path:
    root = Path(str(project or ".")).resolve()
    if not _is_allowed(root):
        raise Denied(f"项目目录不在白名单内：{root}（{ALLOW_ENV}=须含该目录）")
    if not root.is_dir():
        raise Denied(f"项目目录不存在：{root}")
    return root


def _gradlew_path(root: Path) -> Optional[Path]:
    for name in ("gradlew", "gradlew.bat"):
        candidate = root / name
        if candidate.exists():
            return candidate
    return None


def _check_task(task: str) -> str:
    task = str(task or "").strip()
    if not task:
        raise Denied("缺少 task（例如 assembleDebug）")
    if not _TASK_RE.match(task):
        raise Denied(f"task 不在白名单（只允许 assemble*/bundle*/test*/clean）：{task}")
    return task


def _check_extra_args(extra_args: Optional[Sequence[str]]) -> List[str]:
    """extra_args 只收白名单里的 gradle 选项；路径/脚本/属性类参数一律拒。"""
    out: List[str] = []
    for raw in extra_args or []:
        arg = str(raw or "")
        if not _GRADLE_FLAG_RE.match(arg):
            raise Denied(
                f"extra_args 不接受该参数：{arg!r}（只允许 --offline/--no-daemon/"
                "--stacktrace/--info/--console=plain 等构建选项；"
                "-p/--project-dir、-I/--init-script、--include-build、-D 等一律拒绝）")
        out.append(arg)
    return out


def _check_env_extra(env_extra: Optional[Dict[str, str]]) -> Dict[str, str]:
    """env 只收 SDK/JDK 位置键，且值必须是非空短字符串。"""
    out: Dict[str, str] = {}
    for key, value in (env_extra or {}).items():
        if not isinstance(key, str) or not _ENV_KEY_RE.match(key):
            raise Denied(
                f"env 不接受该键：{key!r}（只允许 ANDROID_* 与 JAVA_HOME；"
                "GRADLE_OPTS / JAVA_TOOL_OPTIONS / _JAVA_OPTIONS 会改变执行面）")
        if not isinstance(value, str) or not value or len(value) > 4096:
            raise Denied(f"env[{key}] 必须是非空且不超过 4096 字符的字符串")
        out[key] = value
    return out


# ------------------------------------------------------------------------ build
def build(project: str, task: str = "assembleDebug", timeout_s: float = _BUILD_TIMEOUT,
          extra_args: Optional[Sequence[str]] = None,
          env_extra: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """用项目内 gradlew 构建；退出码 + 产物双判，缺工具链直接 missing。"""
    root = _resolve_project(project)
    task = _check_task(task)
    gradlew = _gradlew_path(root)
    if gradlew is None:
        return {"ok": False, "missing": "gradlew", "project": str(root),
                "hint": "项目里没有 gradlew：请用 gradle wrapper 生成，或改用 apk_build/check"}

    if gradlew.suffix == ".bat":
        if os.name != "nt":
            return {"ok": False, "error": "gradlew.bat_on_non_windows",
                    "project": str(root)}
        cmd: List[str] = [str(gradlew), task]
    else:
        if not os.access(gradlew, os.X_OK):
            return {"ok": False, "error": "gradlew_not_executable",
                    "path": str(gradlew),
                    "hint": f"chmod +x {gradlew}"}
        cmd = [str(gradlew), task]
    cmd += _check_extra_args(extra_args)

    env = os.environ.copy()
    env.update(_check_env_extra(env_extra))

    started = time.time()
    try:
        with _LOCK:
            proc = subprocess.Popen(  # noqa: S603 - 固定 gradlew，shell=False
                cmd, cwd=str(root), env=env, shell=False,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True)
        try:
            out_b, err_b = proc.communicate(timeout=float(timeout_s))
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc.pid)
            try:
                out_b, err_b = proc.communicate(timeout=10)
            except Exception:  # noqa: BLE001
                out_b, err_b = b"", b""
    except FileNotFoundError as exc:
        return {"ok": False, "missing": "gradlew", "error": str(exc)[:200]}
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    exit_code = proc.returncode
    artifacts = _find_apks(root)
    result = {
        "ok": bool(exit_code == 0 and artifacts and not timed_out),
        "project": str(root), "task": task, "exit_code": exit_code,
        "timed_out": timed_out, "elapsed_s": round(time.time() - started, 1),
        "artifacts": artifacts, "artifact_count": len(artifacts),
        "stdout": _tail(out_b.decode("utf-8", "replace")),
        "stderr": _tail(err_b.decode("utf-8", "replace")),
    }
    if timed_out:
        result["error"] = "build_timeout"
    elif exit_code != 0:
        result["error"] = "build_failed"
    elif not artifacts:
        # 退出码 0 但没产物：常见于只跑了 clean 或 task 名写错，明确指出来
        result["ok"] = False
        result["error"] = "no_artifact_found"
        result["hint"] = "退出码为 0 但 build/outputs 下没有 .apk，检查 task 名"
    return result


def _kill_tree(pid: int) -> None:
    import signal as _signal
    try:
        os.killpg(os.getpgid(pid), _signal.SIGTERM)
    except OSError:
        return
    time.sleep(2)
    try:
        os.killpg(os.getpgid(pid), _signal.SIGKILL)
    except OSError:
        pass


def _find_apks(root: Path, limit: int = 20) -> List[Dict[str, Any]]:
    """扫 build/outputs 下的 apk，按修改时间新→旧。"""
    hits: List[Dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in {"src", "res", "assets", "test", "androidTest"}]
        if os.sep + "build" + os.sep not in dirpath + os.sep:
            continue
        for name in filenames:
            if name.endswith(".apk"):
                full = Path(dirpath) / name
                try:
                    stat = full.stat()
                except OSError:
                    continue
                hits.append({"path": str(full), "bytes": stat.st_size,
                             "mtime": stat.st_mtime,
                             "flavor": "release" if "release" in name.lower()
                             or "release" in dirpath.lower() else "debug"})
    hits.sort(key=lambda item: item["mtime"], reverse=True)
    return hits[:limit]


# ------------------------------------------------------------ 设备侧（adb/apksigner）
def _adb_or_missing() -> Optional[str]:
    return shutil.which("adb")


def install(apk: str, device: Optional[str] = None,
            reinstall: bool = True) -> Dict[str, Any]:
    adb = _adb_or_missing()
    if not adb:
        return {"ok": False, "missing": "adb",
                "hint": "装 platform-tools（adb）后重试"}
    target = Path(str(apk or "")).resolve()
    if not _is_allowed(target):
        raise Denied(f"apk 不在白名单内：{target}")
    if not target.exists():
        return {"ok": False, "error": "apk_not_found", "path": str(target)}

    cmd = [adb]
    if device:
        cmd += ["-s", str(device)]
    cmd += ["install", "-r" if reinstall else "-i", str(target)]
    return _run_adb(cmd, timeout_s=180.0)


def screenshot(out: str, device: Optional[str] = None) -> Dict[str, Any]:
    adb = _adb_or_missing()
    if not adb:
        return {"ok": False, "missing": "adb"}
    target = Path(str(out or "")).resolve()
    if not _is_allowed(target):
        raise Denied(f"输出路径不在白名单内：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    cmd = [adb]
    if device:
        cmd += ["-s", str(device)]
    cmd += ["exec-out", "screencap", "-p"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60,  # noqa: S603
                              shell=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    if proc.returncode != 0 or not proc.stdout:
        return {"ok": False, "error": "screencap_failed",
                "stderr": _tail(proc.stderr.decode("utf-8", "replace"), 2000)}
    target.write_bytes(proc.stdout)
    return {"ok": True, "path": str(target), "bytes": len(proc.stdout)}


def logcat(lines: int = 200, package: Optional[str] = None,
           device: Optional[str] = None) -> Dict[str, Any]:
    adb = _adb_or_missing()
    if not adb:
        return {"ok": False, "missing": "adb"}
    cmd = [adb]
    if device:
        cmd += ["-s", str(device)]
    cmd += ["logcat", "-d", "-t", str(int(lines))]
    if package:
        cmd += ["-s", str(package)]
    return _run_adb(cmd, timeout_s=60.0)


def sign(apk: str, keystore: str, alias: str, out: Optional[str] = None,
         store_pass: Optional[str] = None) -> Dict[str, Any]:
    """apksigner 签名；缺工具或缺 keystore 就说缺，不生成假包。"""
    signer = shutil.which("apksigner")
    if not signer:
        return {"ok": False, "missing": "apksigner",
                "hint": "Android build-tools 提供 apksigner"}
    src = Path(str(apk or "")).resolve()
    if not _is_allowed(src) or not src.exists():
        raise Denied(f"apk 不在白名单内或不存在：{src}")
    ks = Path(str(keystore or "")).resolve()
    if not _is_allowed(ks) or not ks.exists():
        raise Denied(f"keystore 不在白名单内或不存在：{ks}")
    dst = Path(str(out or "")).resolve() if out else src
    if not _is_allowed(dst):
        raise Denied(f"输出路径不在白名单内：{dst}")

    cmd = [signer, "sign", "--ks", str(ks), "--ks-key-alias", str(alias),
           "--out", str(dst), str(src)]
    env = None
    if store_pass:
        # 口令不进 argv（ps / /proc/<pid>/cmdline 对同机可见），走 apksigner 的 env: 语法。
        cmd += ["--ks-pass", "env:APK_KEYSTORE_PASS"]
        env = os.environ.copy()
        env["APK_KEYSTORE_PASS"] = str(store_pass)
    result = _run_cmd(cmd, timeout_s=180.0, cwd=str(src.parent), env=env)
    result["out"] = str(dst)
    return result


def _run_adb(cmd: List[str], timeout_s: float) -> Dict[str, Any]:
    return _run_cmd(cmd, timeout_s=timeout_s)


def _run_cmd(cmd: List[str], timeout_s: float, cwd: Optional[str] = None,
             env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=float(timeout_s),  # noqa: S603
                              shell=False, cwd=cwd, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "timeout_s": timeout_s}
    except FileNotFoundError:
        return {"ok": False, "missing": cmd[0]}
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    return {"ok": proc.returncode == 0, "exit_code": proc.returncode,
            "stdout": _tail(proc.stdout.decode("utf-8", "replace")),
            "stderr": _tail(proc.stderr.decode("utf-8", "replace"))}


# ------------------------------------------------------------------- Hub 挂载
def _dispatch(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    params = params or {}
    if action == "check":
        return check(params.get("project"))
    if action == "build":
        return build(str(params.get("project") or "."),
                     str(params.get("task") or "assembleDebug"),
                     float(params.get("timeout_s") or _BUILD_TIMEOUT),
                     params.get("extra_args"), params.get("env"))
    if action == "install":
        return install(str(params.get("apk") or ""), params.get("device"),
                       bool(params.get("reinstall", True)))
    if action == "screenshot":
        return screenshot(str(params.get("out") or ""), params.get("device"))
    if action == "logcat":
        return logcat(int(params.get("lines") or 200), params.get("package"),
                      params.get("device"))
    if action == "sign":
        return sign(str(params.get("apk") or ""), str(params.get("keystore") or ""),
                    str(params.get("alias") or ""), params.get("out"),
                    params.get("store_pass"))
    raise Denied(f"未知 apk_build 动作：{action}")


_ACTIONS = ("check", "build", "install", "screenshot", "logcat", "sign")


def _handler(action: str, fn) -> Any:  # noqa: ANN001
    def _call(params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return fn(params, ctx)
        except Denied as exc:
            return {"ok": False, "denied": True, "action": action,
                    "reason": str(exc)}
    return _call


def register(runtime, **kwargs: Any) -> None:  # noqa: ANN001
    """把 apk_build 的动作挂到一个 AgentRuntime 上。"""
    for action in _ACTIONS:
        runtime.add_handler("apk_build", action,
                            _handler(action, lambda p, c, a=action: _dispatch(a, p)))


def run_action(action: str, params: Dict[str, Any],
               agent_id: str = "local") -> Dict[str, Any]:
    """不经 Hub 直接调用（单测/本机用）。"""
    try:
        return _dispatch(action, params)
    except Denied as exc:
        return {"ok": False, "denied": True, "action": action, "reason": str(exc)}


__all__ = ["check", "build", "install", "screenshot", "logcat", "sign",
           "register", "run_action", "DEFAULT_TIMEOUT"]