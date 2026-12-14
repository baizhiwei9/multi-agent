"""探索循环：最多 N 轮（默认 7），每轮必须升级目标 + 提出新的可证伪问题。

为什么不是"多跑几组参数"
------------------------
参数网格只会沿着已有假设加深；真正的探索要**换问题**：
复现 → 消融 → 对抗 → 优化 → 样本外 → 压力测试 → 上/不上线裁决。

规则
----
1. 每轮必须带 ``new_question`` 和至少一条 ``evidence``；两者缺一，本轮不计分，
   下一轮仍停在同一目标（防止"跑了一堆但没推进"）。
2. 目标顺序固定，但允许 ``add_goal`` 追加项目专属目标（例如"换数据源复核"）。
3. ``should_stop`` 只在：达到最大轮次 / 连续两轮无新信息 / 显式裁决时返回 True。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

ROUND_GOALS: Sequence[Dict[str, Any]] = (
    {"key": "reproduce", "goal": "用原仓库代码复现目标数字",
     "acceptance": ["记录 commit", "原入口命令", "复现值与原文差值"]},
    {"key": "ablate", "goal": "逐组件消融，量出每个部件贡献",
     "acceptance": ["至少 3 个单变量消融", "0/8/20bp 成本口径"]},
    {"key": "attack", "goal": "对抗：安慰剂 / 分区间 / 留一",
     "acceptance": ["随机基线分布", "策略分位", "最差子区间"]},
    {"key": "optimize", "goal": "在约束下优化并给出平台性",
     "acceptance": ["搜索空间", "邻域不塌陷", "MDD/换手约束"]},
    {"key": "oos", "goal": "样本外 / walk-forward",
     "acceptance": ["时间切分", "不重拟合", "OOS 指标"]},
    {"key": "stress", "goal": "压力：换数据源 / 极端年份 / 参数扰动",
     "acceptance": ["至少 2 个压力场景"]},
    {"key": "decide", "goal": "裁决：上 / 不上 / 需要什么才上",
     "acceptance": ["kill criteria", "上线门槛", "残余风险"]},
)


class ExplorationLoop:
    def __init__(self, max_rounds: int = 7, min_evidence: int = 1):
        self.max_rounds = max(1, int(max_rounds))
        self.min_evidence = max(1, int(min_evidence))
        self.goals: List[Dict[str, Any]] = [dict(g) for g in ROUND_GOALS]
        self.history: List[Dict[str, Any]] = []
        self._stalled = 0

    def add_goal(self, key: str, goal: str, acceptance: Optional[Sequence[str]] = None) -> None:
        self.goals.append({"key": key, "goal": goal,
                           "acceptance": list(acceptance or []), "custom": True})

    def current(self) -> Optional[Dict[str, Any]]:
        if len(self.history) >= self.max_rounds:
            return None
        counted = sum(1 for h in self.history if h.get("counted"))
        idx = min(counted, len(self.goals) - 1)
        return self.goals[idx]

    def submit(self, new_question: str, evidence: Sequence[str],
               acceptance_met: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """提交一轮；缺新问题/新证据则判 stalled，不计入推进。"""
        goal = self.current()
        ok = bool(str(new_question or "").strip()) and len(list(evidence or [])) >= self.min_evidence
        entry = {"round": len(self.history) + 1,
                 "goal": (goal or {}).get("key"),
                 "new_question": new_question,
                 "evidence": list(evidence or []),
                 "acceptance_met": list(acceptance_met or []),
                 "counted": ok}
        self.history.append(entry)
        self._stalled = 0 if ok else self._stalled + 1
        return entry

    def should_stop(self) -> Dict[str, Any]:
        if len(self.history) >= self.max_rounds:
            return {"stop": True, "reason": "max_rounds"}
        if self._stalled >= 2:
            return {"stop": True, "reason": "two_stalled_rounds"}
        if self.history and (self.history[-1].get("goal") == "decide"
                             and self.history[-1].get("counted")):
            return {"stop": True, "reason": "decided"}
        return {"stop": False, "reason": ""}

    def summary(self) -> Dict[str, Any]:
        counted = [h for h in self.history if h.get("counted")]
        return {"rounds": len(self.history), "counted": len(counted),
                "max_rounds": self.max_rounds,
                "goals": [h.get("goal") for h in self.history],
                "stop": self.should_stop()}
