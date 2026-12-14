"""计划空间探索——**研究员应用的能力，不在框架层**。

框架的 `plan_graph` 只保留 `validate` / `audit` / `score` 这些纯规则；树搜索
（UCB 选择、扩展、剪枝、回溯）属于「怎么思考」，归研究员应用。把树塞进框架，
等于让每个应用——包括只做多轮对话的 debate——都背一套它不用的机制。

依赖方向也据此定：**应用可以 import 框架的规则，框架不 import 应用**。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ...plan_graph import audit, score, validate

from . import exploration as ex


def search(creator: Any, goal: str = "", *, seed: Optional[Dict[str, Any]] = None,
           breadth: int = 3, depth: int = 2, max_evals: int = 12,
           ucb_c: float = 1.2) -> Dict[str, Any]:
    """在计划空间里探索：**验不过即剪、分数沿父链回传、高分方向再展开一轮**。

    `creator(goal, i, parent) -> plan` 出计划；只接受两参的 creator 也能跑。
    硬验证器用框架的 `validate` + `audit`——不合格的候选不进下一层，也不参与
    选优，探索不能替代校验。

    返回 `{ok, best, nodes, stats, budget}`，`best.path` 是从种子到最优计划的
    整条回溯链。
    """
    def evaluate(plan: Any) -> Dict[str, Any]:
        if not isinstance(plan, dict):
            return {"ok": False, "score": 0.0, "reasons": ["计划必须是对象"]}
        res = validate(plan)
        if not res["ok"]:
            return {"ok": False, "score": 0.0, "reasons": list(res["errors"])[:5]}
        bad = audit(plan)
        if not bad["ok"]:
            return {"ok": False, "score": 0.0, "reasons": list(bad["problems"])[:5]}
        return {"ok": True, "score": score(plan), "reasons": []}

    def expand(plan: Any, k: int, node: Dict[str, Any]) -> List[Any]:
        out: List[Any] = []
        for i in range(k):
            try:
                out.append(creator(goal, i, plan))
            except TypeError:
                out.append(creator(goal, i))
            except Exception:                                      # noqa: BLE001
                continue
        return out

    out = ex.search(expand, evaluate,
                    settings={"enabled": True, "breadth": breadth, "depth": depth,
                              "max_evals": max_evals, "ucb_c": ucb_c},
                    root=seed)
    out["triggered_by"] = "researcher.plan_search"
    return out


__all__ = ["search"]