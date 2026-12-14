"""目标编译（goal → 可比较的数）：**缺必需项就问，不猜**。

为什么单独一层
--------------
探索树只比较 float，而"收益高""更稳""效果更好"是话，不是数。中间必须有
一步把话翻成一组可检查的条件；翻不出来的那部分，只能问提出者——自己填一个
默认值再往下跑，出来的结论没人认。

三条硬规则
----------
1. 缺 `required` 里的键 → 返回 `needs`（每个带问题与候选），`ok=False`，不填默认。
2. 只有显式 `allow_default=True` 才用 `defaults`，且每条必须带 `why`（依据）；
   没写依据的默认一律不填，退回提问。这就是"猜也要猜得靠谱"的落地。
3. 编译不过就 `ok=False`：调用方不许拿没编译的目标去开探索——与"没有
   `evaluate` 就抛 `ExploreError`"是同一条原则，只是位置更靠前。

它不知道业务
------------
这里没有"哪一年""哪个基准""多少成本"。那些是调用方的词表，由 `candidates`
（可选项）和 `defaults`+`why`（有依据的建议）传进来。本模块只保证一件事：
**该问的没问，就不许往下走**。

返回形状
--------
    {"ok": bool, "goal": str, "spec": {...},
     "needs": [{"key", "question", "options"}],
     "assumed": [{"key", "value", "why"}]}

`needs` 为空才 `ok=True`。`assumed` 列的是"我替你定了什么、凭什么"，
可以逐条推翻。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

#: 通用问题的措辞。调用方可用 `questions` 覆盖，但不该改语义（缺就得问）。
DEFAULT_QUESTIONS: Dict[str, str] = {
    "window": "这个目标要在哪段区间上比较？没给区间我不猜——请指定起止，或说"
              "「从哪一年起持有几年」。",
    "metric": "用哪个数衡量？现在只有一句定性的话，还比不了。",
    "horizon": "持有/观测多长？区间长度不给定，算出来的数不可比。",
}


def compile_goal(goal: Any,
                 spec: Optional[Dict[str, Any]] = None,
                 required: Sequence[str] = ("window",),
                 candidates: Optional[Dict[str, Sequence[Any]]] = None,
                 allow_default: bool = False,
                 defaults: Optional[Dict[str, Any]] = None,
                 why: Optional[Dict[str, str]] = None,
                 questions: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """把一句话目标编译成可比较的 spec；缺项进 `needs`，不替调用方决定。

    - `spec`：提出者已经给的条件（有就不问）。
    - `required`：必须有、缺了就得问的键。
    - `candidates`：每个键可选的候选值，只作提示，不自动选。
    - `allow_default`：显式允许"我替你定"。默认 False。
    - `defaults` + `why`：允许时才用；`why` 缺某键时该键仍然进 `needs`
      （无依据的默认不许填）。

    返回见模块 docstring；`ok=False` 时调用方应把这些 `needs` 原样抛给提出者。
    """
    known: Dict[str, Any] = dict(spec or {})
    cand = candidates or {}
    dflt = defaults or {}
    reason = why or {}
    ask = {**DEFAULT_QUESTIONS, **(questions or {})}

    needs: List[Dict[str, Any]] = []
    assumed: List[Dict[str, Any]] = []

    for key in required:
        if known.get(key) not in (None, "", []):
            continue                                    # 已给，不问
        if allow_default and key in dflt and reason.get(key):
            known[key] = dflt[key]
            assumed.append({"key": key, "value": dflt[key], "why": reason[key]})
            continue
        needs.append({"key": key,
                      "question": ask.get(key) or f"{key} 没给，请指定",
                      "options": list(cand.get(key) or [])})

    return {"ok": not needs, "goal": goal if isinstance(goal, str) else str(goal),
            "spec": known, "needs": needs, "assumed": assumed}


def normalize_result(raw: Any) -> Dict[str, Any]:
    """把 `evaluate` 的返回值统一成 `{ok, score, detail}`。

    多目标留在 `detail` 里原样保留——**不折成一个加权分**。折了就等于又回到
    单目标：权重一给，回撤/成本就只是换个数的收益。

    `ok` 是硬约束的结论（可行/不可行），不是分数的函数；缺 `ok` 时按
    `score is not None` 兜底，并在 `detail["_ok_inferred"]` 标明是推出来的。
    """
    if not isinstance(raw, dict):
        return {"ok": False, "score": 0.0,
                "detail": {"_error": f"evaluate 必须返回对象，当前 {type(raw).__name__}"}}
    detail = raw.get("detail")
    if detail is None:
        detail = raw.get("details")
    if detail is None:
        detail = {}
    if not isinstance(detail, dict):
        detail = {"value": detail}
    else:
        detail = dict(detail)
    if raw.get("reasons"):
        detail.setdefault("reasons", list(raw["reasons"])[:5]
                          if isinstance(raw["reasons"], (list, tuple)) else [raw["reasons"]])

    score = raw.get("score")
    try:
        score = float(score) if score is not None else 0.0
    except (TypeError, ValueError):
        score = 0.0
    ok = raw.get("ok")
    if ok is None:
        ok = raw.get("score") is not None
        detail["_ok_inferred"] = True
    return {"ok": bool(ok), "score": score, "detail": detail}


def format_needs(result: Dict[str, Any]) -> str:
    """把 `compile_goal` 的提问排成人能读的一段（直接贴给提出者）。"""
    needs = result.get("needs") or []
    if not needs:
        return "目标已编译完整，可以开始探索。"
    lines = ["目标还差这些，我不猜："]
    for i, n in enumerate(needs, 1):
        line = f"{i}. {n.get('question')}"
        opts = n.get("options") or []
        if opts:
            line += "（候选：" + "、".join(str(o) for o in opts) + "）"
        lines.append(line)
    if result.get("assumed"):
        lines.append("已替你定的（有依据，可推翻）：")
        for a in result["assumed"]:
            lines.append(f"- {a['key']} = {a['value']}：{a['why']}")
    return "\n".join(lines)


__all__ = ["DEFAULT_QUESTIONS", "compile_goal", "normalize_result", "format_needs"]