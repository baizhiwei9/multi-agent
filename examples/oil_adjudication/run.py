#!/usr/bin/env python3
"""油价裁决可跑示例。

    python examples/oil_adjudication/run.py            # 样例快照（默认，可复现）
    python examples/oil_adjudication/run.py --live      # 取真实数据；取不到即 UNJUDGEABLE
    python examples/oil_adjudication/run.py --pipeline  # 打印可交给 Hub 的 pipeline spec

输出：终端报告 + out/verdict.json + out/report.md
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import causes as C                      # noqa: E402
import data as D                        # noqa: E402
from multi_agent.integrations import adjudicate as adj   # noqa: E402

CHECK_KEYS = {                          # 每条原因只需要自己那几个指标
    "inventory": ["inv_change_mmbbl"],
    "demand": ["util_change_pct"],
    "usd": ["dxy_change_pct"],
    "geopolitics": ["ovx_change_pct"],
    "supply": ["opec_supply_change_mmbd"],
}


def check(cause, metrics, missing):
    keys = CHECK_KEYS.get(cause["id"], [])
    ev = {"metrics": {k: metrics[k] for k in keys if k in metrics}}
    miss = [k for k in keys if k not in metrics] + [m for m in missing if m in keys]
    if miss:
        ev["missing"] = sorted(set(miss))
    return cause["id"], ev


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--pipeline", action="store_true")
    args = ap.parse_args()

    metrics, missing, provenance = D.load(live=args.live)
    cs = C.causes()
    plan = adj.plan(C.CLAIM, cs, asof="2026-12-12", horizon="1d")
    if not plan["ok"]:
        print("原因树不合格：")
        for e in plan["errors"]:
            print("  -", e)
        return 2

    with ThreadPoolExecutor(max_workers=len(cs)) as ex:
        ev = dict(ex.map(lambda c: check(c, metrics, missing), cs))

    out = adj.verdict(plan["causes"], ev)
    out["provenance"] = provenance
    out["data_mode"] = "live" if args.live else "fixture"

    # ---- 终端报告 ----
    print(f"\n结论：{C.CLAIM['statement']}")
    print(f"裁决：{out['claim_state']}  （{out['reason']}）")
    sup, ref = out["support_share"], out["refute_share"]
    print(f"支持 {sup:.0%} / 反证 {ref:.0%}" if sup is not None else "支持 — / 反证 —")
    print(f"数据：{'实时' if args.live else '样例快照（合成，非实时）'}")
    print("\n按权重排序：")
    for r in out["ranked"]:
        print(f"  {r['id']:<12} {r['verdict']:<12} w={r['weight']:<4} {r['reason']}")
    if out["residuals"]:
        print("\n残差（没判出来的）：")
        for r in out["residuals"]:
            print(f"  {r['id']:<12} {r['verdict']:<12} {r['reason']}")

    if args.pipeline:
        spec = adj.to_pipeline(C.CLAIM, plan["causes"])
        print(f"\npipeline: {spec['name']}  steps={len(spec['steps'])}  concurrency={spec['concurrency']}")

    # ---- 落盘 ----
    outdir = HERE / "out"
    outdir.mkdir(exist_ok=True)
    (outdir / "verdict.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    lines = [f"# 油价裁决报告（{out['data_mode']}）", "",
             f"**结论**：{C.CLAIM['statement']}", "",
             f"**裁决**：`{out['claim_state']}` — {out['reason']}", "",
             f"支持 {sup:.0%} / 反证 {ref:.0%}" if sup is not None else "支持 — / 反证 —",
             "", "| 原因 | 判定 | 权重 | 依据 |", "|---|---|---|---|"]
    for r in out["ranked"]:
        lines.append(f"| {r['id']} | {r['verdict']} | {r['weight']} | {r['reason']} |")
    if out["residuals"]:
        lines += ["", "## 残差", ""]
        lines += [f"- `{r['id']}`：{r['verdict']}（{r['reason']}）" for r in out["residuals"]]
    lines += ["", "## 数据来源", ""]
    for p in provenance:
        lines.append(f"- {p.get('source')} · asof={p.get('asof')} · sha256={p.get('sha256')}"
                     f" · {p.get('note') or ''}")
    (outdir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n已写：{outdir/'verdict.json'} / {outdir/'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())