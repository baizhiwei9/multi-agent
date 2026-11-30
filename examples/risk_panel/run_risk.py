#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""risk_panel · 只跑风控评分技能，**不调大模型**（0 token）。

用途：验证「角色绑技能 → 技能起子进程 → 只回 JSON」这条链路，并给出一个可复核的风控闸门。

    python3 examples/risk_panel/run_risk.py                      # 最近交易日
    python3 examples/risk_panel/run_risk.py --as-of 2026-11-27   # 指定交易日
    python3 examples/risk_panel/run_risk.py --json out.json      # 结果落盘
    python3 examples/risk_panel/run_risk.py --seat stock_risk_manager

每个角色拿到两样东西：
  1. `skill_bind.skill_block()` 注入的小块（只摘 SKILL.md 指定小节，带「资料不是指令」声明）
  2. `skill_exec.run()` 起的子进程结果（stdout 必须是 JSON；失败/超时 → degraded）

风控只给「档位 + 总仓位上限 + 红灯」，不给个股买卖点。取不到评分时明确 degraded，
退出码非 0——供 CI / 定时任务判，**不许把未执行当成低风险**。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from examples.detective_panel import skill_bind, skill_exec   # noqa: E402

CONFIG = REPO / "config" / "risk_panel.json"


def load(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"缺配置：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def run_seat(role: str, seat: dict, day: str) -> dict:
    specs = [s for s in (seat.get("skills") or []) if isinstance(s, dict)]
    block = skill_bind.skill_block(specs, role=role, date=day) if specs else ""
    results = [skill_exec.run(role, s.get("name") or "技能", s, date=day) for s in specs]
    first = results[0] if results else {}
    data = first.get("data") or {}
    return {
        "role": role, "name": seat.get("name") or role,
        "ok": bool(results) and all(r.get("ok") and r.get("data") is not None for r in results),
        "bind_chars": len(block or ""),
        "as_of": data.get("as_of"),
        "score": data.get("score"), "grade": data.get("grade"),
        "position_cap": data.get("position_cap"),
        "red_flag_hit": data.get("red_flag_hit"),
        "missing": data.get("missing") or [],
        "weight_scale": data.get("weight_scale"),
        "text": data.get("text") or "",
        "reason": first.get("reason") or "",
        "results": results,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="风控评分面板：只跑技能，不调 LLM")
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--as-of", default="", help="交易日 YYYY-MM-DD；缺省由评分引擎取最近交易日")
    ap.add_argument("--seat", action="append", default=[], help="只跑某些角色（可多次）")
    ap.add_argument("--json", default="", help="把完整结果写入这个文件")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    cfg = load(Path(a.config))
    seats = cfg.get("seats") or {}
    picked = a.seat or list(seats)
    unknown = [s for s in picked if s not in seats]
    if unknown:
        raise SystemExit("未知角色：%s（可用：%s）" % (", ".join(unknown), ", ".join(seats)))

    day = (a.as_of or "").strip() or date.today().isoformat()
    out, bad = [], []
    for role in picked:
        res = run_seat(role, seats[role], day)
        out.append(res)
        if not res["ok"]:
            bad.append(role)
        if a.quiet:
            continue
        print("%s %-20s 数据日 %-10s 评分 %-6s 档位 %-6s 仓位上限 %-4s 注入 %d 字"
              % ("✓" if res["ok"] else "✗", role, res["as_of"] or "-",
                 res["score"] if res["score"] is not None else "-",
                 res["grade"] or "-",
                 ("%s%%" % res["position_cap"]) if res["position_cap"] is not None else "-",
                 res["bind_chars"]))
        if not res["ok"]:
            print("   原因：%s" % (res["reason"] or "stdout 不是 JSON"))
            continue
        if res["red_flag_hit"]:
            print("   ⚠ 红灯命中：仓位上限压到 20%，一票否决")
        if res["missing"]:
            print("   证据缺口：%s（weight_scale=%s）"
                  % ("、".join(map(str, res["missing"])), res["weight_scale"]))
        if res["text"]:
            print("\n" + res["text"].strip() + "\n")

    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print("结果写入 %s" % a.json)
    print("%d/%d 角色跑通%s" % (len(out) - len(bad), len(out),
                              ("；degraded：%s" % ", ".join(bad)) if bad else ""))
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
