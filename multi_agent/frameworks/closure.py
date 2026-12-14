"""收口闸门：契约通过 + 长出知识，才算这一步/这个任务完成。

为什么单独一层
--------------
步骤 succeeded 只说明"跑完了"。真实失败长这样：目标只是对象名、交付物是某标的
报告、收益是负的——每步都 succeeded，合起来没回答任何问题。所以收口要同时看：

1. `contract.ok`：目标带问题、交付物同型、验收可检查；
2. `knowledge.verdict`：`answered_question` 或 `new_knowledge`；`no_gain` /
   `conflict` 都算没过——没长知识、或者证据互相打架，都不能报完成。

不通过就抛 `ClosureError`（调用方接住后应打回补证据），不是记一条 warning 放行。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

from . import hypothesis


class ClosureError(RuntimeError):
    """收口条件不满足：契约未通过，或没有产生知识。"""


def check(contract: Optional[Dict[str, Any]] = None,
          hypotheses: Optional[Sequence[Dict[str, Any]]] = None,
          outcome: Any = None) -> Dict[str, Any]:
    """返回 `{ok, reasons, knowledge}`；`ok=False` 时 `reasons` 逐条写清缺什么。"""
    reasons = []
    if contract is not None and not contract.get("ok"):
        reasons.extend(str(n.get("question") or n) for n in (contract.get("needs") or []))
        reasons = reasons or ["目标契约未通过"]

    k = hypothesis.knowledge(hypotheses or [])
    if k["verdict"] == "no_gain":
        reasons.append(
            f"没有产生知识：{k['pending']} 条假设仍 pending、{k['inconclusive']} 条 inconclusive")
    elif k["verdict"] == "conflict":
        for c in k.get("conflicts") or []:
            reasons.append(f"证据冲突：{' vs '.join(str(x) for x in c.get('claims') or [])}")
    return {"ok": not reasons, "reasons": reasons, "knowledge": k}


def gate(contract: Optional[Dict[str, Any]] = None,
         hypotheses: Optional[Sequence[Dict[str, Any]]] = None,
         outcome: Any = None) -> Dict[str, Any]:
    """`check` 的强制版：不通过直接抛 `ClosureError`。"""
    result = check(contract, hypotheses, outcome)
    if not result["ok"]:
        raise ClosureError("；".join(result["reasons"]))
    return result