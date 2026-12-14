"""多目标与奖励函数：把"高收益"从单目标标量，升级为可配置的目标向量 + 约束。

为什么单目标不够
----------------
只最大化收益，搜索一定会选到"高收益高回撤"的角点；只最小化回撤，又会选到空仓。
真实偏好是**多目标 + 硬约束**：
    收益 ↑、回撤 ↓、换手 ↓、稳健性 ↑，同时 MDD ≤ 25%、成本 ≤ 10bp、不许前视。
本模块把这三层分开，不提前标量化：

1. ``Metric``：目标（方向、权重、可接受区间）；
2. ``Constraint``：硬约束（不满足直接淘汰，不参与加权）；
3. ``ObjectiveSpec``：三种裁决方式——
   - ``pareto``：保留非支配解，交给人/下一轮按偏好选；
   - ``weighted``：归一化加权 + 风险惩罚（奖励函数）；
   - ``lexicographic``：先保约束，再按优先级逐级比。

纯 stdlib，0 token；指标由项目方以 dict 传入，不绑定任何仓库/任务。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence


@dataclass
class Metric:
    name: str
    direction: str = "max"          # max / min
    weight: float = 1.0
    floor: Optional[float] = None   # 低于/高于此值记 0 分（软边界）
    cap: Optional[float] = None


@dataclass
class Constraint:
    name: str
    op: str                          # "<=" / ">=" / "<" / ">"
    value: float
    hard: bool = True


@dataclass
class ObjectiveSpec:
    metrics: List[Metric] = field(default_factory=list)
    constraints: List[Constraint] = field(default_factory=list)
    mode: str = "pareto"             # pareto / weighted / lexicographic
    risk_aversion: float = 1.0       # weighted 模式下对接近约束的惩罚
    priority: Sequence[str] = ()     # lexicographic 的指标顺序

    # ---------- 约束 ----------
    def violations(self, rec: Dict[str, Any]) -> List[str]:
        out = []
        for c in self.constraints:
            if c.name not in rec:
                # 硬约束指标缺失 = 无法证明满足，不能当作通过。
                if c.hard:
                    out.append(f"{c.name}=missing 不满足硬约束")
                continue
            v = float(rec[c.name])
            ok = {"<=": v <= c.value, ">=": v >= c.value,
                  "<": v < c.value, ">": v > c.value}.get(c.op, True)
            if not ok:
                out.append(f"{c.name}={v:.3f} 不满足 {c.op}{c.value}")
        return out

    def feasible(self, rec: Dict[str, Any]) -> bool:
        return not self.violations(rec)

    # ---------- 支配 / Pareto ----------
    def dominates(self, a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        better_or_equal = True
        strictly = False
        for m in self.metrics:
            if m.name not in a or m.name not in b:
                return False
            av, bv = float(a[m.name]), float(b[m.name])
            good = av >= bv if m.direction == "max" else av <= bv
            strict = av > bv if m.direction == "max" else av < bv
            better_or_equal = better_or_equal and good
            strictly = strictly or strict
        return better_or_equal and strictly

    def pareto(self, records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        recs = [r for r in records if self.feasible(r)]
        return [r for r in recs
                if not any(self.dominates(o, r) for o in recs if o is not r)]

    # ---------- 标量化（奖励函数） ----------
    def _norm(self, name: str, v: float, lo: float, hi: float) -> float:
        if hi <= lo:
            return 0.5
        x = (v - lo) / (hi - lo)
        m = next((m for m in self.metrics if m.name == name), None)
        if m and m.direction == "min":
            x = 1.0 - x
        return max(0.0, min(1.0, x))

    def utility(self, rec: Dict[str, Any], pool: Sequence[Dict[str, Any]]) -> float:
        if not self.feasible(rec):
            return -1e9
        score = 0.0
        for m in self.metrics:
            if m.name not in rec:
                continue
            vals = [float(r[m.name]) for r in pool if m.name in r]
            if not vals:
                continue
            lo, hi = min(vals), max(vals)
            x = self._norm(m.name, float(rec[m.name]), lo, hi)
            if m.floor is not None and float(rec[m.name]) < m.floor:
                x = 0.0
            if m.cap is not None and float(rec[m.name]) > m.cap:
                x = 0.0
            score += m.weight * x
        # 风险惩罚：越接近硬约束越扣分（鼓励留 margin）
        for c in self.constraints:
            if c.name in rec:
                v = float(rec[c.name])
                if c.op == "<=" and c.value:
                    score -= self.risk_aversion * 0.05 * max(0.0, v / c.value - 0.8)
        return score

    def select(self, records: Sequence[Dict[str, Any]],
               preference: Optional[Dict[str, float]] = None) -> Optional[Dict[str, Any]]:
        recs = [r for r in records if self.feasible(r)]
        if not recs:
            return None
        if self.mode == "pareto":
            front = self.pareto(recs)
            if preference:
                # 偏好 = 指标权重，在 Pareto 前沿上做加权
                best, best_v = None, -1e18
                for r in front:
                    score = 0.0
                    for m in self.metrics:
                        if m.name not in r:
                            continue
                        vals = [float(x[m.name]) for x in front if m.name in x]
                        if not vals:
                            continue
                        score += preference.get(m.name, 0.0) * self._norm(
                            m.name, float(r[m.name]), min(vals), max(vals))
                    v = score
                    if v > best_v:
                        best, best_v = r, v
                return best
            return front[0] if front else None
        if self.mode == "weighted":
            return max(recs, key=lambda r: self.utility(r, recs))
        if self.mode == "lexicographic":
            order = list(self.priority) or [m.name for m in self.metrics]
            recs = sorted(recs, key=lambda r: tuple(
                -float(r[k]) if next((m.direction for m in self.metrics
                                      if m.name == k), "max") == "max" else float(r[k])
                for k in order if k in r))
            return recs[0]
        raise ValueError(f"未知 mode: {self.mode}")


def default_spec() -> ObjectiveSpec:
    """高收益任务的默认目标：收益优先，回撤/换手/成本设硬约束。"""
    return ObjectiveSpec(
        metrics=[Metric("full", "max", 1.0), Metric("y2025", "max", 0.6),
                 Metric("mdd", "min", 0.5), Metric("turnover", "min", 0.2)],
        constraints=[Constraint("mdd", "<=", 25.0), Constraint("cost_bp", "<=", 10)],
        mode="pareto",
    )
