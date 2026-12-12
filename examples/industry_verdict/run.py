#!/usr/bin/env python3
"""行业裁决端到端示例：票据 → 原因 → 取数 → 裁决 → 报告。

    python examples/industry_verdict/run.py --industry 半导体 --asof 2026-12-11 --fixture
    python examples/industry_verdict/run.py --industry 半导体 --asof 2026-12-11 --live

链路（每一段都能单独拿出来验）：

    planner.build("industry", goal)     # spec + 5 张票（每张带 refute）
      → planner.causes(ticket_doc)      # 票 → adjudicate 的 causes
      → market_data.run_action(...)     # 按 check.capability/action 取数
      → market_data.evidence(...)       # 按这条原因要的 key 裁一刀
      → adjudicate.verdict(...)         # 四值判定 + 汇总 + 残差

`--fixture` 用 `fixtures/` 里的合成数据（离线可跑、可复现）；`--live` 走本地数据仓，
取不到的票一律 UNJUDGEABLE——**缺数不算失败，退出码仍为 0**。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from multi_agent.integrations import adjudicate as adj          # noqa: E402
from multi_agent.integrations import market_data                # noqa: E402
from multi_agent.integrations import planner                    # noqa: E402

#: 本地数据仓源码（可用环境变量覆盖）；不存在时相关票自然进 missing
DATAHUB_SRC = (os.environ.get("DATAHUB_SRC")
               or "/home/work/dumate/5eaa88f7d2d5403f9ae855f5fcfd7f34/workspace/projects/"
                  "AnchorStructor/datahub-multi-tier")
AK_DATA_SRC = (os.environ.get("AK_DATA_SRC")
               or "/home/work/dumate/5eaa88f7d2d5403f9ae855f5fcfd7f34/workspace/ak-data")

FIXTURE = HERE / "fixtures" / "industry_2026-12-11.json"
OUT = HERE / "out"


def add_paths() -> None:
    for p in (AK_DATA_SRC, DATAHUB_SRC):
        if p and Path(p).exists() and str(Path(p)) not in sys.path:
            sys.path.insert(0, str(p))


def _since(asof: str, days: int) -> str:
    d = date(int(asof[:4]), int(asof[4:6]), int(asof[6:]))
    return (d - timedelta(days=days)).strftime("%Y%m%d")


def _params(cause: dict, asof: str) -> dict:
    """票据参数 + 本次运行的日期窗口：取数层只认这些键，goal 是叙述不传。"""
    p = dict((cause.get("check") or {}).get("params") or {})
    p.setdefault("asof", asof)
    p.setdefault("trade_date", asof)
    p.setdefault("since", _since(asof, 180))
    return p


def collect(causes, *, asof: str, live: bool) -> tuple[dict, list]:
    """逐票取数 → 裁成该条原因的 evidence；返回 (evidence_by_id, 取数台账)。"""
    fixture = None if live else json.loads(FIXTURE.read_text(encoding="utf-8"))
    evidence, ledger = {}, []
    for c in causes:
        chk = c.get("check") or {}
        cap, action = chk.get("capability"), chk.get("action")
        if live:
            fetched = market_data.run_action(cap, action, _params(c, asof))
        else:
            fetched = ((fixture or {}).get("fetched") or {}).get(c["id"])
            if fetched is None:
                fetched = {"metrics": {}, "missing": market_data.KEYS.get(f"{cap}.{action}", []),
                           "source": "fixture", "asof": None, "window": "",
                           "note": "fixture 里没有这条原因的样例"}
            fetched = dict(fetched, source=f"{fetched.get('source')}（fixture 合成）")
        ev = market_data.evidence(c, fetched)
        evidence[c["id"]] = ev
        ledger.append({"id": c["id"], "capability": cap, "action": action,
                       "got": ev["metrics"], "missing": ev["missing"],
                       "source": ev.get("source"), "asof": ev.get("asof"),
                       "window": ev.get("window"), "note": ev.get("note")})
    return evidence, ledger


def render(out: dict, claim: dict, causes: list, ledger: list, *, mode: str,
           industry: str, asof: str) -> str:
    sup, ref = out.get("support_share"), out.get("refute_share")
    fmt = (lambda v: "—" if v is None else f"{v:.0%}")
    lines = [
        f"# 行业裁决报告（{mode}）", "",
        f"**结论**：{claim.get('statement')}", "",
        f"**裁决**：`{out['claim_state']}` — {out['reason']}", "",
        f"**支持占比** {fmt(sup)} / **反证占比** {fmt(ref)}"
        f"（只统计能判的原因；缺数据的不进分母）", "",
        f"- 行业：{industry}　asof：{asof}　数据模式：{mode}", "",
        "## 逐条原因", "",
        "| 原因 | 判定 | 权重 | 依据 | 来源 | asof | 窗口 |",
        "|---|---|---|---|---|---|---|",
    ]
    by_id = {c["id"]: c for c in causes}
    led = {x["id"]: x for x in ledger}
    for r in out["ranked"]:
        c, e = by_id.get(r["id"], {}), led.get(r["id"], {})
        lines.append(
            f"| {r['id']}：{c.get('statement', '')} | **{r['verdict']}** | {r['weight']} | "
            f"{r['reason']} | {e.get('source') or '—'} | {e.get('asof') or '—'} | "
            f"{e.get('window') or '—'} |")

    lines += ["", "## 残差（没判出来的，以及缺的是什么）", ""]
    if not out["residuals"]:
        lines.append("- 无：每条原因都判到了 SUPPORTED / REFUTED")
    for r in out["residuals"]:
        e = led.get(r["id"], {})
        miss = "、".join(e.get("missing") or []) or "（未标注）"
        lines.append(f"- `{r['id']}`：{r['verdict']}（{r['reason']}）→ 缺：{miss}"
                     f"；取数入口 {e.get('source') or '—'}")

    lines += ["", "## 取数台账", "", "| 原因 | 动作 | 拿到的指标（值） | 缺的指标 | 备注 |",
              "|---|---|---|---|---|"]
    for x in ledger:
        got = "、".join(f"{k}={v}" for k, v in (x["got"] or {}).items()) or "—"
        lines.append(f"| {x['id']} | {x['capability']}.{x['action']} | {got} | "
                     f"{('、'.join(x['missing']) if x['missing'] else '—')} | "
                     f"{x.get('note') or ''} |")

    lines += ["", "## 结论边界", "",
              "- 这是**票据层**的裁决：每条原因只由它自己的 expect/refute 决定，"
              "不做跨票加权叙事；支持的权重过半不等于行情会照做。",
              "- 缺数据的票判 UNJUDGEABLE 且**不进分母**——"
              "所以本结论的适用范围只到「能判的那几条」。",
              "- 景气是**代理口径**（PPI 分项/PMI），不是行业专项指标；"
              "资金流是单日主力净额口径，跨日/跨源不可比大小。",
              "- 超额收益按中证全A（000985.CSI）作基准；两序列对齐到共同末日，"
              "行业数据晚于基准时不外推。",
              "- 数据窗口与来源见「取数台账」；判据阈值（如 PE 分位 35/65）"
              "写在票据里，不是本报告临时改的。", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--industry", default="半导体")
    ap.add_argument("--asof", default=date.today().strftime("%Y-%m-%d"))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--fixture", action="store_true", help="用合成样例（默认，离线可跑）")
    g.add_argument("--live", action="store_true", help="走本地数据仓；缺数即 UNJUDGEABLE")
    args = ap.parse_args()

    asof = args.asof.replace("-", "")
    mode = "live" if args.live else "fixture"
    if args.live:
        add_paths()

    goal = f"判断{args.industry}行业未来一个季度的相对强弱与驱动"
    built = planner.build("industry", goal, industry=args.industry, asof=asof)
    if not built.get("ok"):
        print("票据不合格（这是代码/模板问题，不是缺数据）：")
        for e in built.get("errors") or []:
            print("  -", e)
        return 2

    cause_doc = planner.causes(built, asof=asof)
    if not cause_doc.get("ok"):
        print("票据转原因失败：")
        for e in cause_doc.get("errors") or []:
            print("  -", e)
        return 2
    claim, causes = cause_doc["claim"], cause_doc["causes"]

    evidence, ledger = collect(causes, asof=asof, live=args.live)
    out = adj.verdict(causes, evidence)          # 四值判定 + 汇总 + 残差
    out["claim"] = claim                          # 报告用：claim 的叙述文本
    out["data_mode"] = mode
    out["industry"] = args.industry

    OUT.mkdir(exist_ok=True)
    (OUT / "verdict.json").write_text(
        json.dumps({"verdict": out, "ledger": ledger, "causes": causes},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    report = render(out, claim, causes, ledger, mode=mode,
                    industry=args.industry, asof=asof)
    (OUT / "report.md").write_text(report + "\n", encoding="utf-8")

    print(f"claim_state: {out['claim_state']}  （{out['reason']}）")
    sup, ref = out.get("support_share"), out.get("refute_share")
    print(f"支持 {sup:.0%} / 反证 {ref:.0%}" if sup is not None else "支持 — / 反证 —")
    for r in out["ranked"]:
        print(f"  {r['id']:<12} {r['verdict']:<12} w={r['weight']:<4} {r['reason']}")
    if out["residuals"]:
        print("残差：")
        for r in out["residuals"]:
            print(f"  {r['id']:<12} {r['verdict']:<12} {r['reason']}")
    print(f"报告：{OUT / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())