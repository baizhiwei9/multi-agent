"""澄清闸：规划前先问清楚，禁止"默认一个解释就开干"。

这次的问题不是规划器不会拆任务，而是**它在信息不足时选了默认值**：
"流形因子映射"被默认成 tda_spd，"优化提高"被默认成"跑赢沪深300"。
本模块把"歧义"变成阻塞项：要么用户选，要么流程停在 need_user，
绝不允许规划器自己挑一个解释继续。

槽位（slot）
------------
- target：研究对象（仓库 + task key）
- metric：成功指标（收益/回撤/夏普/多目标）
- period：评估区间
- constraints：成本/回撤上限/是否允许 proxy
- deliverable：交付物（机制/代码 vs 某个策略报告）

规则：target / metric / period 为 blocking；缺一个就 need_user。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence


class NeedUserInput(Exception):
    def __init__(self, questions: List[Dict[str, Any]]):
        self.questions = questions
        super().__init__("need_user_input: " + ", ".join(q["id"] for q in questions))


@dataclass
class Question:
    id: str
    text: str
    options: List[Dict[str, str]] = field(default_factory=list)
    default: Optional[str] = None
    blocking: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "question": self.text, "options": self.options,
                "default": self.default, "blocking": self.blocking}


@dataclass
class Slot:
    name: str
    blocking: bool = True
    # 用户原话/上下文里出现这些词，视为已说明
    keywords: Sequence[str] = ()


DEFAULT_SLOTS: Sequence[Slot] = (
    Slot("target", True, ("tda_spd", "industry_rotation_dynamic", "sector_rotation",
                          "流形因子映射", "流形旋转", "task key")),
    Slot("metric", True, ("收益", "年化", "夏普", "回撤", "MDD", "calmar")),
    Slot("period", True, ("2021", "2022", "2025", "2026", "全区间", "近一年")),
    Slot("constraints", False, ("成本", "bp", "回撤上限", "换手", "proxy")),
    Slot("deliverable", False, ("报告", "代码", "框架", "机制", "策略")),
)


class ClarifyGate:
    def __init__(self, slots: Sequence[Slot] = DEFAULT_SLOTS,
                 candidates: Optional[Sequence[Dict[str, str]]] = None):
        self.slots = list(slots)
        self.candidates = list(candidates or [])
        self.answers: Dict[str, str] = {}

    def _known(self, slot: Slot, request: str, context: Dict[str, Any]) -> bool:
        if slot.name in context and context[slot.name]:
            return True
        text = str(request or "")
        if slot.name == "target":
            # 只认精确 task key；标题/口头描述一律确认（防止"流形因子映射"被猜成别的）
            return any(k in text for k in
                       ("industry_rotation_dynamic", "tda_spd", "sector_rotation"))
        return any(k and k in text for k in slot.keywords)

    def inspect(self, request: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        context = context or {}
        questions: List[Question] = []
        missing = []
        for slot in self.slots:
            if self._known(slot, request, context) or slot.name in self.answers:
                continue
            missing.append(slot.name)
            if slot.name == "target":
                opts = self.candidates or [
                    {"id": "industry_rotation_dynamic", "label": "流形因子映射（行业轮动动态）"},
                    {"id": "tda_spd", "label": "流形旋转（TDA-SPD）"},
                    {"id": "other", "label": "其他（我补充路径/task key）"},
                ]
                questions.append(Question("target", "要做的是哪个任务？", opts, blocking=True))
            elif slot.name == "metric":
                questions.append(Question("metric", "成功指标是什么？", [
                    {"id": "y2025", "label": "2025 单年收益"},
                    {"id": "full", "label": "全区间累计收益"},
                    {"id": "full_mdd", "label": "收益 + 回撤（多目标）"},
                    {"id": "sharpe", "label": "夏普/Calmar"},
                ], blocking=True))
            elif slot.name == "period":
                questions.append(Question("period", "评估区间？", [
                    {"id": "2021_2026", "label": "2021–2026 全区间"},
                    {"id": "2025", "label": "2025 单年"},
                    {"id": "2022_2026", "label": "2022 起"},
                    {"id": "2025_2026", "label": "2025–2026 至今"},
                ], blocking=True))
            elif slot.name == "constraints":
                questions.append(Question("constraints", "成本和回撤约束？", [
                    {"id": "c10_mdd25", "label": "10bp 成本，MDD ≤ 25%（推荐）"},
                    {"id": "c8_mdd20", "label": "8bp 成本，MDD ≤ 20%"},
                    {"id": "none", "label": "不设约束（只看收益）"},
                ], blocking=False))
            elif slot.name == "deliverable":
                questions.append(Question("deliverable", "交付物是？", [
                    {"id": "strategy", "label": "策略优化结果（收益/回撤）"},
                    {"id": "mechanism", "label": "框架机制/代码"},
                    {"id": "both", "label": "两者都要"},
                ], blocking=False))
        blocking = [q.to_dict() for q in questions if q.blocking]
        return {"status": "need_user" if blocking else "ok",
                "questions": [q.to_dict() for q in questions],
                "missing": missing,
                "blocking": len(blocking)}

    def answer(self, qid: str, option_id: str) -> None:
        if not any(q.id == qid for q in self._last_questions()):
            pass
        self.answers[qid] = option_id

    def _last_questions(self) -> List[Question]:
        return []

    def require(self, request: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        rep = self.inspect(request, context)
        if rep["status"] == "need_user":
            raise NeedUserInput([q for q in rep["questions"] if q["blocking"]])
        return rep

    def contract_fields(self) -> Dict[str, str]:
        return dict(self.answers)
