"""仓库测试执行（capability=`tester`，action=`run`）—— 把"这个项目自己的测试"接进流水线。

只做一件事：在目标仓里跑一次测试命令，把结果结构化成 `{ok, passed, failed, tail}`。
不做断言改写、不改代码、不联网。默认 `python -m pytest -q`，可用 params.cmd 覆盖。
"""
from __future__ import annotations

import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_PASSED = re.compile(r"(\d+) passed")
_FAILED = re.compile(r"(\d+) failed")
_ERRORS = re.compile(r"(\d+) error")


def run(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """params：repo_root（必填）、cmd（可选，列表）、timeout_s（默认 300）、tail_bytes（默认 4000）"""
    params = params or {}
    raw_root = params.get("repo_root")
    root = Path(raw_root) if isinstance(raw_root, str) and raw_root.strip() else None
    if root is None or not root.is_dir():
        return {"ok": False, "error": "no_repo_root", "passed": 0, "failed": 0}
    raw_cmd = params.get("cmd") or [sys.executable, "-m", "pytest", "-q", "--no-header"]
    if isinstance(raw_cmd, str):
        cmd: Sequence[str] = shlex.split(raw_cmd)
    elif isinstance(raw_cmd, (list, tuple)):
        cmd = [str(x) for x in raw_cmd]
    else:
        return {"ok": False, "error": "bad_cmd", "passed": 0, "failed": 0}
    if not cmd:
        return {"ok": False, "error": "empty_cmd", "passed": 0, "failed": 0}
    try:
        timeout = float(params.get("timeout_s") or 300)
    except (TypeError, ValueError):
        timeout = 300.0
    try:
        tail_bytes = max(0, int(params.get("tail_bytes") or 4000))
    except (TypeError, ValueError):
        tail_bytes = 4000
    t0 = time.time()
    try:
        proc = subprocess.run(list(cmd), cwd=str(root), capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout {timeout:.0f}s", "passed": 0, "failed": 0,
                "duration_s": round(time.time() - t0, 2), "cmd": list(cmd)}
    except OSError as exc:
        return {"ok": False, "error": f"exec failed: {exc}", "passed": 0, "failed": 0,
                "duration_s": round(time.time() - t0, 2), "cmd": list(cmd)}

    out = (proc.stdout or "") + (proc.stderr or "")
    tail = out[-tail_bytes:] if tail_bytes else ""
    passed = int(_PASSED.search(out).group(1)) if _PASSED.search(out) else 0
    failed = int(_FAILED.search(out).group(1)) if _FAILED.search(out) else 0
    errors = int(_ERRORS.search(out).group(1)) if _ERRORS.search(out) else 0
    return {
        "ok": proc.returncode == 0,
        "code": proc.returncode,
        "passed": passed, "failed": failed, "errors": errors,
        "duration_s": round(time.time() - t0, 2),
        "cmd": list(cmd),
        "tail": tail,
    }


TEST_ACTIONS: Sequence[str] = ("run",)


def register(runtime: Any, capability: str = "tester") -> None:
    for action in TEST_ACTIONS:
        runtime.add_handler(capability, action,
                            (lambda a: (lambda p, c: run(p, c)))(action))
