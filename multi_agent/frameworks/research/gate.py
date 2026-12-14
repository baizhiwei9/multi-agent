"""把偷懒审计挂成一个 Agent 动作：`research_gate/check`。

用法（任意流水线加一步）：
    {"name": "research_gate", "capability": "research_gate", "action": "check",
     "params": {"record": "${steps.explore.result.record}",
                "min_rounds": 3, "require_original": True}}

fail 直接抛异常 → coordinator 把这一步判 failed/degraded，不允许"偷懒"进入报告。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .laziness import LazinessAuditor, RunRecord


def check(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    raw = params.get("record") or (params.get("run") or {}).get("record") or {}
    rec = RunRecord(**raw) if isinstance(raw, dict) else raw
    auditor = LazinessAuditor(
        min_rounds=int(params.get("min_rounds") or 3),
        require_original=bool(params.get("require_original", True)),
    )
    rep = auditor.audit(rec)
    if rep["verdict"] == "fail":
        codes = [f["code"] for f in rep["findings"] if f["severity"] == "error"]
        raise AssertionError("laziness gate failed: " + ", ".join(codes))
    return rep


def register(runtime: Any) -> None:
    runtime.add_handler("research_gate", "check", check)
