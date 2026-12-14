"""多路交叉一致性：**单路支持只是弱证据，异向要标冲突**。

为什么单拎出来
--------------
一条结论从一条路径得到，和从两条独立路径得到，可信度不是"多一点"，
是"性质不同"：单路可能是过拟合、口径错、数据源错；两路独立仍同向，
才排除了"某一路特有的错"。所以判定要写成规则，不靠模型口头说"我也觉得"。

规则（`need` 默认 2）
--------------------
- 只有 supported ≥ need 且没有 refuted → `supported`
- 只有 refuted ≥ need 且没有 supported → `refuted`
- 两向都有 → `conflict`（不是"多数票"，是明确的分歧，要人看）
- 其余（含只有 1 路）→ `inconclusive`，并标 `weak=True`

不投票、不做加权：加权会把"一条强路径"抬成多数，掩盖它可能是唯一出错的那条。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

VERDICTS = ("supported", "refuted", "inconclusive")


def _norm(v: Any) -> str:
    s = str(v or "").strip().lower()
    return s if s in ("supported", "refuted", "inconclusive") else "inconclusive"


def agree(votes: Optional[Iterable[Dict[str, Any]]], need: int = 2) -> Dict[str, Any]:
    """把多路结论收成一个判定。

    votes: `[{"route": "s36回测", "verdict": "supported"}, ...]`
    返回：`{verdict, need, n_routes, n_supported, n_refuted, weak, conflict_routes, by_route}`
    """
    votes = list(votes or [])
    by_route: Dict[str, str] = {}
    for v in votes:
        route = str((v or {}).get("route") or "").strip() or f"route{len(by_route) + 1}"
        by_route[route] = _norm((v or {}).get("verdict"))

    sup = [r for r, v in by_route.items() if v == "supported"]
    ref = [r for r, v in by_route.items() if v == "refuted"]
    need = max(1, int(need))

    if sup and ref:
        verdict = "conflict"
    elif len(sup) >= need and not ref:
        verdict = "supported"
    elif len(ref) >= need and not sup:
        verdict = "refuted"
    else:
        verdict = "inconclusive"

    return {
        "verdict": verdict,
        "need": need,
        "n_routes": len(by_route),
        "n_supported": len(sup),
        "n_refuted": len(ref),
        "weak": len(by_route) < need,
        "conflict_routes": {"supported": sup, "refuted": ref} if verdict == "conflict" else {},
        "by_route": by_route,
    }