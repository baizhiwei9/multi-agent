#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TDA-SPD 60 因子探针：读 `<task>/out/latest.json`（新）或 `data/tda_60sim_state.json`（旧）。

    python3 tda_60_probe.py --dir <case/tda_60> [--top 5]

⚠️ 该算法的完整名单只写在 md 报告里，落盘 JSON 若只有 `last_picks_snapshot`
（`date` + `all_codes`），本探针只能给**代码**，name/score 缺失会照实留空，
不猜名称、不猜分数。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path


def norm(code: str) -> str:
    c = str(code or "").strip()
    if "." in c:
        return c.upper()
    if c.isdigit() and len(c) == 6:
        return c + (".SH" if c[0] in "69" else ".SZ" if c[0] in "03" else ".BJ")
    return c


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("TDA60_DIR", ""))
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args(argv)
    if not a.dir or not Path(a.dir).is_dir():
        print(json.dumps({"ok": False, "seat": "tda_60", "reason": "没给或找不到任务目录：%r" % a.dir},
                         ensure_ascii=False))
        return 0
    root = Path(a.dir)
    latest = root / "out" / "latest.json"
    state = root / "data" / "tda_60sim_state.json"
    src, picks, asof, note = None, [], "", ""

    if latest.is_file():
        try:
            data = json.load(open(latest, encoding="utf-8"))
        except ValueError:
            data = {}
        rows = data.get("picks") or data.get("top") or []
        for i, r in enumerate(rows[: max(1, a.top)], 1):
            picks.append({"code": norm(r.get("code") or r.get("ts_code")), "name": r.get("name") or "",
                          "rank": int(r.get("rank") or i), "score": r.get("score") or r.get("mom"),
                          "reason": r.get("reason") or "", "evidence": {"tags": ["TDA-SPD"]}})
        src = str(latest)
        asof = str(data.get("as_of") or data.get("date") or "")
        note = data.get("note") or ""

    if not picks and state.is_file():
        s = json.load(open(state, encoding="utf-8"))
        snap = s.get("last_picks_snapshot") or {}
        codes = snap.get("all_codes") or []
        d = str(snap.get("date") or "")
        asof = "%s-%s-%s" % (d[:4], d[4:6], d[6:8]) if len(d) == 8 and d.isdigit() else d
        for i, c in enumerate(codes[: max(1, a.top)], 1):
            picks.append({"code": norm(c), "name": "", "rank": i, "score": None,
                          "reason": "来自模拟账户 last_picks_snapshot（无名称与分数，报告在 out/*.md）",
                          "evidence": {"tags": ["TDA-SPD"]}})
        src, note = str(state), "只有持仓快照，明细看 out/tda_60_daily_*.md"

    if not picks:
        md = sorted(glob.glob(str(root / "out" / "tda_60_daily_*.md")))
        reason = "没有 out/latest.json，也没有 data/tda_60sim_state.json"
        if md:
            reason += "；已有报告 %s，但报告里是 md 表格，未接 picks 契约" % Path(md[-1]).name
        print(json.dumps({"ok": False, "seat": "tda_60", "reason": reason}, ensure_ascii=False))
        return 0

    print(json.dumps({"ok": True, "seat": "tda_60", "as_of": asof, "picks": picks,
                      "meta": {"source": src, "title": "TDA-SPD 60 因子", "cadence": "daily",
                               "note": note, "n": len(picks)}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())