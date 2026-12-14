"""目标契约：把一句请求拆成 goal / non_goals / deliverable / acceptance，并挡两类锚定错误。

为什么需要这一层
----------------
只要没有契约，**第一个被点名的具体对象就会变成目标**：用户问「你看一下 TDA 那套
东西有没有探索能力」，执行侧就把「TDA 的策略报告」当成交付物，跑完收益表就报
"succeeded"。这不是执行不力，是框架没有一层在开头问：**这个对象要回答什么问题？
交付物跟问题同型吗？怎么算回答了？**

三条检查（缺就报 needs，不替提出者决定）
----------------------------------------
1. **锚定检查**：`goal` 只是对象名（"TDA"、"行业轮动"、"Multi-Agent"）时不算目标，
   要问「这个对象要回答什么问题」——把名词当目标，后面必然滑向"执行一个项目"。
2. **同型检查**：`goal` 是机制/是非问题时，`deliverable` 不能是「某标的的报告/回测
   收益」——那是执行项目的产物，不是机制结论。同型不匹配直接报 needs。
3. **可检查检查**：`acceptance` 每条都要带数字阈值、可核对字段或产物名；写「效果
   要好」这种话不算验收标准，等于没有验收。

`non_goals` 是防范围膨胀的：没写就报 needs（`strict=True`），因为"顺便把 X 也做了"
正是从缺 non_goals 开始的。

返回形状
--------
    {"ok": bool, "kind": "mechanism|question|decision|object|delivery",
     "contract": {"goal","non_goals","deliverable","acceptance"},
     "needs": [{"key","question","options"}], "warnings": [...]}
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

#: 出现这些词 = 目标在问机制/原因/判断，而不是在指一个对象
_QUESTION_WORDS = ("为什么", "是否", "是不是", "能不能", "能否", "有没有", "如何", "怎么",
                   "哪些", "哪个", "哪儿", "机制", "原因", "结论", "判断", "验证", "评估",
                   "提升", "优化", "对比", "区别", "差距", "定位", "诊断", "能不能")
#: 出现这些词 = 目标是交付一件东西（可以做，但别把结论问题做成交付问题）
_DELIVERY_WORDS = ("交付", "产出", "生成一份", "写一份", "做一份", "出个", "导出一个")
#: 交付物写成这些 = 大概率是"执行项目"的产物，不是问题答案
_EXECUTION_ARTIFACTS = ("报告", "回测", "净值", "收益表", "曲线", "图表", "截图", "日报")

#: 验收标准里必须出现其一，否则不可检查
_CHECKABLE_MARKS = ("%", "≥", "≤", "<", ">", "=", "条", "个", "秒", "行", "字", "次",
                    "字段", "路径", "命令", "测试", "pytest", ".py", ".csv", ".md", ".json")


def classify(goal: str) -> str:
    """粗判目标类型：object / mechanism / question / decision / delivery。

    只做一件事：**能不能看出这不是一句对象名**。看不出就按 object 处理并提问，
    宁可多问一句，也不要把名词当目标往下跑。
    """
    text = (goal or "").strip()
    if not text:
        return "object"
    if any(w in text for w in _DELIVERY_WORDS):
        return "delivery"
    if any(w in text for w in _QUESTION_WORDS):
        return "question"
    # 去掉空白后很短、且没有动词性词 => 只是对象名
    return "object" if len(text) <= 12 and " " not in text else "mechanism"


def _checkable(item: Any) -> bool:
    text = str(item or "")
    return bool(text) and any(m in text for m in _CHECKABLE_MARKS)


def build(request: Any = "",
          goal: Optional[str] = None,
          non_goals: Optional[Sequence[str]] = None,
          deliverable: Optional[str] = None,
          acceptance: Optional[Sequence[str]] = None,
          strict: bool = True) -> Dict[str, Any]:
    """构造并检查契约。`request` 只作记录，不参与判定（判定只看四个字段）。

    `strict=True`（默认）时 `non_goals` 为空也报 needs——范围不划，后面一定膨胀。
    """
    goal_text = (goal or (request if isinstance(request, str) else "") or "").strip()
    kind = classify(goal_text)
    needs: List[Dict[str, Any]] = []
    warnings: List[str] = []

    if not goal_text:
        needs.append({"key": "goal", "question": "这次要回答的问题是什么（不是要做的对象）？",
                      "options": []})
    elif kind == "object":
        needs.append({"key": "goal_anchor",
                      "question": f"「{goal_text}」是对象，不是目标：它要回答什么问题？"
                                  "（例如「它有没有 X 能力」「为什么 Y 会失效」）",
                      "options": []})

    if not deliverable:
        needs.append({"key": "deliverable", "question": "交付物是什么？",
                      "options": []})
    elif kind in ("question", "mechanism") and any(a in deliverable for a in _EXECUTION_ARTIFACTS):
        needs.append({"key": "deliverable_mismatch",
                      "question": f"目标是问题（{goal_text[:24]}…），交付物却写成「{deliverable}」："
                                  "这是执行项目的产物，不是问题的答案。交付物应是什么？",
                      "options": ["机制/改动/补丁", "结论与证据", "仍要报告（请说明为什么）"]})

    acc = [a for a in (acceptance or []) if str(a).strip()]
    if not acc:
        needs.append({"key": "acceptance", "question": "怎么算完成？至少一条可检查的标准。",
                      "options": []})
    else:
        for i, item in enumerate(acc, 1):
            if not _checkable(item):
                needs.append({"key": f"acceptance[{i}]",
                              "question": f"验收第 {i} 条「{item}」不可检查：要带数字阈值、"
                                          "字段名或产物名。",
                              "options": []})

    ng = [n for n in (non_goals or []) if str(n).strip()]
    if not ng:
        (needs if strict else warnings).append(
            {"key": "non_goals", "question": "哪些明确不做？（不写会顺手扩范围）", "options": []}
            if strict else "non_goals 为空：范围没划，容易顺手扩大")

    contract = {"goal": goal_text, "kind": kind, "non_goals": ng,
                "deliverable": deliverable or "", "acceptance": acc}
    return {"ok": not needs, "kind": kind, "contract": contract,
            "needs": needs, "warnings": warnings}


def format_needs(result: Dict[str, Any]) -> str:
    """把 needs 排成能直接贴给提出者的一段话。"""
    needs = result.get("needs") or []
    if not needs:
        return "目标契约已通过：目标带问题、交付物与问题同型、验收可检查。"
    lines = ["这个请求还不能开跑，缺的是："]
    for i, n in enumerate(needs, 1):
        opts = n.get("options") or []
        line = f"{i}. {n.get('question')}"
        if opts:
            line += "（可选：" + "、".join(str(o) for o in opts) + "）"
        lines.append(line)
    return "\n".join(lines)