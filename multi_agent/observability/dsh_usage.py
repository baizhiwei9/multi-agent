"""Read provider-reported token usage from DSH session logs (node + zstd).

The framework's own calls are recorded by :mod:`multi_agent.observability.usage_store`;
DSH-hosted agent calls don't pass through that ledger.  This module only reads token
numbers and model names, never message text.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


def sessions_dir() -> Path:
    raw = os.environ.get("DSH_SESSIONS_DIR")
    if raw:
        return Path(raw).expanduser()
    home = os.environ.get("DSH_HOME")
    if home:
        return Path(home).expanduser() / "sessions"
    return Path.home() / ".dsh" / "sessions"


def node_bin() -> str:
    return (os.environ.get("DSH_NODE_EXECUTABLE") or shutil.which("node") or "").strip()


def collect_sessions(since: datetime, until: datetime, *,
                     sessions: Optional[Path] = None,
                     node: Optional[str] = None,
                     timeout: int = 120) -> Dict[str, Any]:
    """Return per-(session, preset, model) token rows in ``[since, until)``.

    Fails soft: the result carries ``error`` instead of raising.
    """
    exe = (node or node_bin()).strip()
    if not exe:
        return {"error": "没找到 node（DSH_NODE_EXECUTABLE / PATH）"}
    script = Path(__file__).with_name("dsh_usage.mjs")
    if not script.exists():
        return {"error": f"缺少 {script}"}
    target = sessions or sessions_dir()
    if not target.exists():
        return {"error": f"DSH sessions 目录不存在：{target}"}
    cmd = [exe, str(script), "--sessions", str(target),
           "--since", since.astimezone().isoformat(timespec="seconds"),
           "--until", until.astimezone().isoformat(timespec="seconds"),
           "--presets", "*", "--session-ids", "", "--by-session"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"读取 DSH 会话失败：{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        return {"error": f"dsh_usage 退出码 {proc.returncode}：{(proc.stderr or proc.stdout)[-300:]}"}
    try:
        raw = json.loads(proc.stdout or "{}")
    except ValueError:
        return {"error": "dsh_usage 输出不是 JSON"}
    rows = raw.get("sessions") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return {"error": "dsh_usage 输出缺少 sessions"}
    return {"rows": rows, "sessions_dir": raw.get("sessions_dir"),
            "files_scanned": int(raw.get("files_scanned") or 0),
            "files_skipped": int(raw.get("files_skipped") or 0),
            "duplicate_messages": int(raw.get("duplicate_messages") or 0),
            "errors": raw.get("errors") or []}


def summarize_rows(rows: Iterable[Dict[str, Any]], *,
                   caller: str = "DSH 会话") -> Dict[str, Any]:
    """Summarize per-session rows with the same pricing as usage_store."""
    try:
        from .cost import UsageLedger
    except Exception as exc:  # noqa: BLE001
        return {"error": f"multi_agent.observability.cost 不可用：{exc}"}
    ledger = UsageLedger()
    calls_by_model: Dict[str, int] = {}
    total_calls = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = str(row.get("model") or "未知模型")
        calls = int(row.get("calls") or 0)
        total_calls += calls
        calls_by_model[model] = calls_by_model.get(model, 0) + calls
        ledger.add(caller, {
            "prompt_tokens": int(row.get("prompt") or 0),
            "cached_tokens": int(row.get("cached") or 0),
            "completion_tokens": int(row.get("completion") or 0),
        }, model=model)
    summary = ledger.summary()
    for row in summary.get("rows") or []:
        row["calls"] = calls_by_model.get(str(row.get("model") or ""),
                                          row.get("calls", 0))
    summary.update({"events": total_calls, "calls": total_calls,
                    "metered": total_calls, "unmetered": 0})
    return summary
