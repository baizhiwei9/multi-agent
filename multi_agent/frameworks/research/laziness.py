"""偷懒审计：把常见的"看起来做了、其实没做"逐条变成可判定的 finding。

为什么需要它
------------
研究任务里最贵的不是算错，而是**用替代品交付**：
没拉源码就用别人的快照、没跑原实现就用自己重写的、没验证就用一个数字交差。
这些行为在日志里都"成功"，只有对抗式检查才能拆出来。

判定原则
--------
1. 有官方源却用 proxy → error（不是 warn）；
2. 数字结论没有 artifact 引用 → error；
3. 跳过步骤没有 reason → error；
4. 只跑一条路径 / 少于一(min_rounds)轮 → warn（探索深度不足）；
5. 改的是别的任务（scope drift）→ error。

输出
----
``audit()`` 返回 ``{verdict, score, findings[], counts}``；
``score`` 0-100，越高越懒；``verdict``: pass / warn / fail。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class RunRecord:
    """一次研究运行的"自述"；由项目方在每一步填，审计官只读。"""

    target: str = ""                     # 任务 key（如 industry_rotation_dynamic）
    source: Dict[str, Any] = field(default_factory=dict)
    # source: {"repo","commit","pulled":bool,"ran_original":bool,"path":...}
    proxies: List[Dict[str, Any]] = field(default_factory=list)
    # proxies: [{"used","official","reason","disclosed":bool}]
    claims: List[Dict[str, Any]] = field(default_factory=list)
    # claims: [{"text","evidence":[artifact...],"verified":bool,"numeric":bool}]
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    # attempts: [{"step","status":"done|skipped|failed","reason"}]
    rounds: List[Dict[str, Any]] = field(default_factory=list)
    # rounds: [{"goal","new_question","evidence":[...]}]
    artifacts: List[str] = field(default_factory=list)
    cost_model: bool = False
    touched_target: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target": self.target, "source": self.source, "proxies": self.proxies,
            "claims": self.claims, "attempts": self.attempts, "rounds": self.rounds,
            "artifacts": self.artifacts, "cost_model": self.cost_model,
            "touched_target": self.touched_target,
        }


_WEIGHTS = {
    "no_source_pull": 30, "not_original_code": 30, "unverified_claim": 20,
    "skip_without_reason": 15, "scope_drift": 30, "proxy_undisclosed": 10,
    "single_path": 10, "no_cost_model": 10, "early_stop": 10,
}


class LazinessAuditor:
    def __init__(self, min_rounds: int = 3, require_original: bool = True):
        self.min_rounds = max(1, int(min_rounds))
        self.require_original = bool(require_original)

    # ---------- 单条检查 ----------
    def _findings(self, rec: RunRecord) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []

        def add(code: str, severity: str, message: str, evidence: Any = None,
                fix: str = "") -> None:
            out.append({"code": code, "severity": severity, "message": message,
                        "evidence": evidence, "fix": fix})

        src = rec.source or {}
        if not src.get("pulled") or not src.get("commit"):
            add("no_source_pull", "error",
                "没有记录源码拉取/commit：研究对象不是拉下来的那一份",
                {"source": src}, "先 clone/pull 目标仓库并记录 HEAD commit")
        if self.require_original and src.get("pulled") and not src.get("ran_original"):
            add("not_original_code", "error",
                "拉了源码但没有跑原实现（用重写/近似替代）",
                {"source": src}, "先用原仓库入口跑一次，记录命令与输出，再做改写")

        for p in rec.proxies or []:
            if not p.get("disclosed", False):
                add("proxy_undisclosed", "warn",
                    f"用了 proxy 但没披露：{p.get('used')} 顶替 {p.get('official')}",
                    p, "在结论里标注 proxy 及其与官方口径的差异")
            if p.get("official") and p.get("official_available", True) and not p.get("justified", False):
                add("proxy_undisclosed", "error",
                    f"官方源可用却用 proxy：{p.get('used')} 顶替 {p.get('official')}",
                    p, "先尝试官方源；失败要留失败证据，不能静默替代")

        for c in rec.claims or []:
            if c.get("numeric") and not c.get("evidence"):
                add("unverified_claim", "error",
                    f"数字结论没有 artifact：{str(c.get('text'))[:60]}",
                    c, "把命令/CSV/JSON 路径挂到结论上")
            elif c.get("numeric") and not c.get("verified", False):
                add("unverified_claim", "warn",
                    f"结论未复核：{str(c.get('text'))[:60]}", c, "至少用一个独立口径复核")

        for a in rec.attempts or []:
            if a.get("status") == "skipped" and not str(a.get("reason") or "").strip():
                add("skip_without_reason", "error",
                    f"步骤被跳过且没写原因：{a.get('step')}", a,
                    "写清'为什么跳过 / 试过什么失败'，失败也算证据")

        if rec.touched_target is False:
            add("scope_drift", "error", "产物没有碰到目标任务（改的是别的任务）",
                {"target": rec.target}, "把 run 绑到 task key，产物路径必须落在该任务下")

        if len(rec.rounds or []) < self.min_rounds:
            add("single_path", "warn",
                f"只做了 {len(rec.rounds or [])} 轮（要求 ≥{self.min_rounds}）",
                {"rounds": len(rec.rounds or [])}, "按探索轮次补齐：复现→消融→对抗→优化→样本外")

        if not rec.cost_model:
            add("no_cost_model", "warn", "收益结论没有成本口径", {},
                "至少给 0/8/20bp 三档，并报换手")

        # 早停：最后一轮没有新问题/新证据
        if rec.rounds:
            last = rec.rounds[-1]
            if not str(last.get("new_question") or "").strip() or not last.get("evidence"):
                add("early_stop", "warn", "最后一轮没有新的可证伪问题或新证据",
                    last, "要么补一轮，要么写明'为什么已经到达边界'")
        return out

    # ---------- 汇总 ----------
    def audit(self, rec: RunRecord) -> Dict[str, Any]:
        findings = self._findings(rec)
        score = 0
        for f in findings:
            w = _WEIGHTS.get(f["code"], 5)
            score += w if f["severity"] == "error" else max(1, w // 2)
        score = min(100, score)
        errors = sum(1 for f in findings if f["severity"] == "error")
        warns = sum(1 for f in findings if f["severity"] == "warn")
        verdict = "fail" if errors else ("warn" if warns or score >= 20 else "pass")
        return {"verdict": verdict, "score": score,
                "counts": {"error": errors, "warn": warns, "info": 0},
                "findings": findings, "target": rec.target}

    def assert_ok(self, rec: RunRecord) -> None:
        """给流水线用的硬闸：fail 直接抛，不让"偷懒"进入下一环。"""
        rep = self.audit(rec)
        if rep["verdict"] == "fail":
            raise AssertionError("laziness gate failed: " +
                                 "; ".join(f["code"] for f in rep["findings"]
                                           if f["severity"] == "error"))
