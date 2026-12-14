"""假设级台账：记「猜了什么、怎么验的、结果如何、为什么失败」。

与 `research/ledger.py` 的区别
----------------------------
那份记的是**步骤**（做没做完：pending/running/passed）；这份记的是**假设**
（这条猜想被支持还是被否、为什么），用来避免下次重复猜同一个错方向。

三条纪律
--------
1. **只记结论，不记推理**：claim / verdict / reason / scope，别把大段上下文写进来；
2. **否证也要记**：refuted 与 supported 一样有价值，`inconclusive` 要写缺什么证据；
3. **查重按 claim+scope**：同一假设在不同区间/口径下可以重记，同一区间重复记要能看见。

存储是 jsonl（一行一条），追加写，不覆盖历史。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


class HypothesisLedger:
    def __init__(self, path: str | Path = "hypothesis_ledger.jsonl"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ---------- 写 ----------
    def record(self, hypothesis: Dict[str, Any], verdict: str, *,
               evidence: Any = None, reason: str = "", scope: str = "",
               routes: Optional[Iterable[Dict[str, Any]]] = None,
               experiment_id: str = "",
               round_no: Optional[int] = None,
               meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        h = dict(hypothesis or {})
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "claim": str(h.get("claim") or "").strip(),
            "test": str(h.get("test") or "").strip(),
            "falsify_if": str(h.get("falsify_if") or "").strip(),
            "verdict": str(verdict or "").strip().lower(),
            "reason": str(reason or "").strip(),
            "scope": str(scope or "").strip(),
            "experiment_id": str(experiment_id or h.get("experiment_id") or "").strip(),
            "round": int(round_no) if round_no is not None else None,
            "meta": dict(meta or {}),
            "evidence": evidence,
            "routes": list(routes or []),
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    # ---------- 读 ----------
    def rows(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def lookup(self, claim_contains: str = "", scope: str = "",
               limit: int = 20) -> List[Dict[str, Any]]:
        key = str(claim_contains or "").strip()
        rows = [r for r in self.rows()
                if (not key or key in str(r.get("claim") or ""))
                and (not scope or scope == str(r.get("scope") or ""))]
        return rows[-int(limit):]

    def feedback(self, scope: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        """给下一轮猜测用的反馈：同一 claim 只取最后一次结论，按时间排序。

        只返回可放进 prompt 的短字段，不把大段 evidence 全塞回模型。
        """
        rows = [r for r in self.rows()
                if not scope or scope == str(r.get("scope") or "")]
        last: Dict[str, tuple[int, Dict[str, Any]]] = {}
        for i, r in enumerate(rows):
            last[str(r.get("claim") or "")] = (i, r)
        ordered = [r for _, r in sorted(last.values(), key=lambda x: x[0])]
        out: List[Dict[str, Any]] = []
        for r in ordered[-max(1, int(limit)):]:
            out.append({
                "claim": r.get("claim", ""),
                "verdict": r.get("verdict", ""),
                "reason": r.get("reason", ""),
                "experiment_id": r.get("experiment_id", ""),
            })
        return out

    def seen(self, claim: str, scope: str = "") -> bool:
        """同一 claim + scope 已出现过（不论支持还是否证）。"""
        c = str(claim or "").strip()
        return any(r.get("claim") == c
                   and (not scope or str(r.get("scope") or "") == scope)
                   for r in self.rows())

    def summary(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for r in self.rows():
            counts[r.get("verdict") or "unknown"] = counts.get(r.get("verdict") or "unknown", 0) + 1
        return counts