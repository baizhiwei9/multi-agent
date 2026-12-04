"""情景合成器：互斥情形 → 概率 → 读法权重 → 合成权重 + 敏感性。

为什么放进通用框架
------------------
「这件事是 A 还是 B？各占多少？对结论权重影响多大？」在宏观、商品、行业、
公司事件上都一样。区别只在情形怎么命名。所以这里只做**算术**：

    · 情形必须互斥（A/B/C），概率合计 100%；
    · 每种情形下给每个「读法/驱动」一个权重（合计 100%）；
    · 合成权重 = Σ 情形概率 × 该情形下的权重；
    · 再做敏感性：某个情形概率 ±10 个百分点，主导读法会不会翻。

它替代的是「拍一个权重」：报告里 42% 特有折价 / 30% 重排 / 28% 总量冲击，
是先给情形 A/B 概率 0.55/0.45，再在两情形下分别给读法权重，最后加权出来的。

用法
----
    from multi_agent.frameworks.scenario import ScenarioBook

    book = ScenarioBook([
        {"id": "A", "label": "书面不利结论", "prob": 0.55,
         "weights": {"特有折价": 0.35, "竞争重排": 0.30, "总量冲击": 0.35}},
        {"id": "B", "label": "施压辞职", "prob": 0.45,
         "weights": {"特有折价": 0.50, "竞争重排": 0.30, "总量冲击": 0.20}},
    ])
    book.compose()        # 合成权重 + 主导读法
    book.sensitivity()    # 概率 ±10pp 时主导读法是否翻转

命令行：

    python -m multi_agent.frameworks.scenario --input scenarios.json
"""
from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence

#: 概率和允许的误差（浮点累加）
PROB_TOL = 1e-6


class ScenarioBook:
    """互斥情形加权合成。"""

    name = "scenario"

    def __init__(self, scenarios: Sequence[Mapping[str, Any]],
                 readings: Optional[Sequence[str]] = None) -> None:
        """
        Args:
            scenarios: ``[{"id","label","prob","weights":{读法: 权重}}, ...]``。
            readings: 读法名清单；省略时取所有情形里出现过的键（并集）。
        """
        self.scenarios: List[Dict[str, Any]] = []
        for row in scenarios or []:
            if not isinstance(row, Mapping):
                continue
            weights = {str(k): float(v) for k, v in (row.get("weights") or {}).items()}
            self.scenarios.append({
                "id": str(row.get("id") or f"S{len(self.scenarios) + 1}"),
                "label": str(row.get("label") or ""),
                "prob": float(row.get("prob") or 0.0),
                "weights": weights,
            })
        if readings:
            self.readings = [str(r) for r in readings]
        else:
            self.readings = list(dict.fromkeys(
                k for s in self.scenarios for k in s["weights"]))

    # ── 校验：把「不能算」的情况说清楚，而不是算出一个看着正常的数
    def validate(self) -> List[str]:
        problems: List[str] = []
        if len(self.scenarios) < 2:
            problems.append("至少需要两个互斥情形")
        if not self.readings:
            problems.append("没有任何读法/驱动权重")
        total = sum(s["prob"] for s in self.scenarios)
        if abs(total - 1.0) > 1e-3:
            problems.append(f"情形概率合计 {total:.4f}，应为 1.0")
        for s in self.scenarios:
            if s["prob"] < 0:
                problems.append(f"情形 {s['id']} 概率为负")
            wsum = sum(s["weights"].values())
            if s["weights"] and abs(wsum - 1.0) > 1e-3:
                problems.append(f"情形 {s['id']} 权重合计 {wsum:.4f}，应为 1.0")
            if not s["weights"]:
                problems.append(f"情形 {s['id']} 没有权重")
        return problems

    # ── 合成：Σ prob × weight，并给出主导读法
    def compose(self) -> Dict[str, Any]:
        problems = self.validate()
        total = sum(s["prob"] for s in self.scenarios)
        norm = total if abs(total - 1.0) > PROB_TOL and total > 0 else 1.0
        composite: Dict[str, float] = {}
        for reading in self.readings:
            val = 0.0
            for s in self.scenarios:
                val += (s["prob"] / norm) * float(s["weights"].get(reading) or 0.0)
            composite[reading] = round(val, 6)
        comp_sum = sum(composite.values())
        if comp_sum and abs(comp_sum - 1.0) > 1e-3:
            composite = {k: round(v / comp_sum, 6) for k, v in composite.items()}
            normalized = True
        else:
            normalized = False
        ordered = sorted(composite.items(), key=lambda kv: -kv[1])
        return {
            "ok": not problems,
            "problems": problems,
            #: 各情形自己的权重也一并回传：报告要出「情形 × 读法」表，
            #: 没有 weights 就只能让报告层反过来猜输入结构（issue #112 实测踩到）。
            "scenarios": [{"id": s["id"], "label": s["label"],
                           "prob": round(s["prob"] / norm, 4),
                           "weights": {k: round(float(v), 6)
                                       for k, v in s["weights"].items()}}
                          for s in self.scenarios],
            "composite": composite,
            "ranked": [{"reading": k, "weight": v} for k, v in ordered],
            "dominant": ordered[0][0] if ordered else "",
            "dominant_share": ordered[0][1] if ordered else None,
            "normalized": normalized,
            "prob_normalized": abs(total - 1.0) > PROB_TOL,
            "note": ("概率/权重未归一，已按比例归一" if normalized else
                     "合成权重已归一" if abs(comp_sum - 1.0) <= 1e-3 else
                     "合成权重合计不为 1，检查输入"),
        }

    # ── 敏感性：某个情形概率 ±delta，主导读法是否翻转
    def sensitivity(self, delta: float = 0.1) -> Dict[str, Any]:
        base = self.compose()
        base_dom = base.get("dominant")
        moves: List[Dict[str, Any]] = []
        for s in self.scenarios:
            for sign in (+1, -1):
                shifted = [dict(x) for x in self.scenarios]
                target = next(x for x in shifted if x["id"] == s["id"])
                new_prob = min(1.0, max(0.0, target["prob"] + sign * delta))
                delta_real = new_prob - target["prob"]
                target["prob"] = new_prob
                others = [x for x in shifted if x["id"] != s["id"]]
                rest = sum(x["prob"] for x in others)
                if rest > 0 and abs(delta_real) > 0:
                    scale = (1.0 - new_prob) / rest
                    for x in others:
                        x["prob"] = x["prob"] * scale
                book = ScenarioBook(shifted, readings=self.readings)
                res = book.compose()
                shift = {k: round(res["composite"].get(k, 0.0) - base["composite"].get(k, 0.0), 4)
                         for k in self.readings}
                max_move = max(shift.values(), key=abs) if shift else 0.0
                moves.append({
                    "scenario": s["id"], "delta": round(delta_real, 4),
                    "dominant": res["dominant"],
                    "dominant_flip": res["dominant"] != base_dom,
                    "max_weight_move": max_move,
                })
        flips = [m for m in moves if m["dominant_flip"]]
        return {
            "base_dominant": base_dom,
            "delta": delta,
            "moves": moves,
            "flips": flips,
            "robust": not flips,
            "note": ("主导读法不随 ±delta 翻转" if not flips else
                     f"概率挪动 {delta:+.0%} 就会翻转，结论对情形判断敏感"),
        }

    # ── 起点 vs 修正：把「我原来怎么想、后来怎么改」并排列出来
    def compare(self, before: Mapping[str, float]) -> Dict[str, Any]:
        now = self.compose()["composite"]
        rows: List[Dict[str, Any]] = []
        for reading in self.readings:
            old = float((before or {}).get(reading) or 0.0)
            rows.append({"reading": reading, "before": round(old, 4),
                         "after": round(now.get(reading, 0.0), 4),
                         "change": round(now.get(reading, 0.0) - old, 4)})
        rows.sort(key=lambda r: -abs(r["change"]))
        return {"rows": rows, "changed": [r for r in rows if abs(r["change"]) >= 0.02]}


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="情景合成器：情形概率 × 读法权重 → 合成")
    ap.add_argument("--input", required=True, help="JSON：{scenarios:[...], readings:[...]}")
    ap.add_argument("--delta", type=float, default=0.1, help="敏感性步长，默认 0.1")
    ap.add_argument("--before", default=None, help="起点权重 JSON（给 compare）")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    with open(args.input, encoding="utf-8") as fh:
        data = json.load(fh)
    rows = data.get("scenarios") if isinstance(data, dict) else data
    book = ScenarioBook(rows or [], readings=(data.get("readings") if isinstance(data, dict) else None))
    out: Dict[str, Any] = {"compose": book.compose(), "sensitivity": book.sensitivity(args.delta)}
    if args.before:
        with open(args.before, encoding="utf-8") as fh:
            out["compare"] = book.compare(json.load(fh))
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        open(args.out, "w", encoding="utf-8").write(text)
        print(f"写入 {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())