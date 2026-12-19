#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""游戏产业链：用 Harness 账本跑一遍，产出调用图 + 角色台账 + 费用图。

    python examples/harness_game_chain.py --out /tmp/game_chain_harness
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[0]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from multi_agent.harness import Policy, StudyController  # noqa: E402


def build(out_dir: str) -> dict:
    c = StudyController("游戏产业链分析", "游戏产业链",
                        policy=Policy(max_calls=24, max_depth=7, max_width=8),
                        run_id="run_game_20261218", as_of="2026-12-18")
    plan = c.dispatch("chain_orchestrator", "plan")
    c.finish(plan.call_id, "ok", tokens=1200, cost=0.02)

    gate = c.dispatch("plan_audit", "gate", parent=plan.call_id)
    c.finish(gate.call_id, "ok", tokens=900, cost=0.01)

    cal = c.dispatch("calendar", "scan", parent=gate.call_id)
    c.finish(cal.call_id, "ok", tokens=300, cost=0.00)

    up = c.dispatch("chain_upstream", "research", parent=gate.call_id)
    c.finish(up.call_id, "failed", tokens=2100, cost=0.05, reason="超时")
    up2 = c.retry(up.call_id)
    c.finish(up2.call_id, "ok", tokens=2600, cost=0.08)

    mid = c.dispatch("chain_midstream", "research", parent=gate.call_id)
    c.finish(mid.call_id, "ok", tokens=2400, cost=0.07)

    down = c.dispatch("chain_downstream", "research", parent=gate.call_id)
    c.finish(down.call_id, "ok", tokens=2200, cost=0.06)

    val = c.dispatch("chain_valuation", "research", parent=gate.call_id)
    c.finish(val.call_id, "degraded", tokens=1800, cost=0.05,
             reason="可比公司口径不适用")
    alt = c.switch(val.call_id, "chain_valuation", "research_alt",
                   reason="改用 PS 分位与管线折现")
    c.finish(alt.call_id, "ok", tokens=1600, cost=0.04)

    synth = c.dispatch("chain_synth", "synthesize", parent=alt.call_id)
    c.finish(synth.call_id, "ok", tokens=3200, cost=0.10)

    accept = c.dispatch("plan_audit", "accept", parent=synth.call_id)
    c.finish(accept.call_id, "ok", tokens=800, cost=0.01)

    log = c.dispatch("logger", "record", parent=synth.call_id)
    c.finish(log.call_id, "ok", tokens=0, cost=0.00)

    report = c.dispatch("chain_report", "build", parent=log.call_id)
    c.finish(report.call_id, "ok", tokens=1500, cost=0.03)

    audit = c.dispatch("auditor", "report", parent=report.call_id)
    c.finish(audit.call_id, "ok", tokens=700, cost=0.01)

    return c.closeout(out_dir, title="游戏产业链 · 角色调用与费用")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(os.getcwd(), "out", "game_chain_harness"))
    args = ap.parse_args()
    res = build(args.out)
    print("dir:", res["dir"])
    print("summary:", res["summary"])
    print("limits:", res["limits"])
    print("files:", res["json"], res["md"], res["graph"], res["chart"])


if __name__ == "__main__":
    main()