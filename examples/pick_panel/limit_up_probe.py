#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""涨停预测 TOP20 探针：读 `_shared/limit_up_predictor/output/daily_top20_*.json`。

    python3 limit_up_probe.py --dir <output 目录> [--mode morning|noon] [--top 5]

输出统一选股 JSON；`score` = 预测概率（0–1），`tags` = 概率分位。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path


def norm(code: str) -> str:
    c = str(code or "").strip().lower()
    if c.startswith(("sh", "sz", "bj")) and len(c) == 8:
        return "%s.%s" % (c[2:], c[:2].upper())
    if "." in c:
        return c.upper()
    if c.isdigit() and len(c) == 6:
        return c + (".SH" if c[0] in "69" else ".SZ" if c[0] in "03" else ".BJ")
    return c


def pick_file(dir_path: Path, mode: str) -> Path | None:
    pat = "daily_top20_*_%s.json" % mode if mode else "daily_top20_*.json"
    files = sorted(glob.glob(str(dir_path / pat)))
    return Path(files[-1]) if files else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("LIMIT_UP_DIR", ""),
                    help="limit_up_predictor/output 目录；也可设 LIMIT_UP_DIR")
    ap.add_argument("--mode", default=os.environ.get("LIMIT_UP_MODE", ""), help="morning / noon")
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args(argv)

    if not a.dir or not Path(a.dir).is_dir():
        print(json.dumps({"ok": False, "seat": "limit_up", "reason":
                          "没给或找不到 output 目录：%r（用 --dir 或设 LIMIT_UP_DIR）" % a.dir},
                         ensure_ascii=False))
        return 0
    path = pick_file(Path(a.dir), a.mode)
    if path is None:
        print(json.dumps({"ok": False, "seat": "limit_up", "reason":
                          "%s 下没有 daily_top20_*_%s.json" % (a.dir, a.mode or "*")},
                         ensure_ascii=False))
        return 0
    data = json.load(open(path, encoding="utf-8"))
    rows = data.get("top20") or []
    picks = []
    for row in rows[: max(1, a.top)]:
        prob = row.get("pred_prob")
        picks.append({"code": norm(row.get("code")), "name": row.get("name") or "",
                      "rank": int(row.get("rank") or len(picks) + 1),
                      "score": round(float(prob), 4) if isinstance(prob, (int, float)) else None,
                      "reason": "涨停概率 %.1f%%；分位 %s；%s" % (
                          (prob or 0) * 100, row.get("percentile"), row.get("industry") or ""),
                      "evidence": {"industry": row.get("industry") or "",
                                   "pred_prob": prob, "close": row.get("close"),
                                   "percentile": row.get("percentile"),
                                   "direction": "long", "tags": ["涨停预测"]}})
    print(json.dumps({"ok": bool(picks), "seat": "limit_up",
                      "as_of": str((data.get("date") or ""))[:10], "picks": picks,
                      "meta": {"source": str(path), "title": "涨停预测 TOP20（%s）" % (data.get("mode") or ""),
                               "cadence": "daily", "note": "全市场 %s 只打分取前 20" % data.get("total_stocks"),
                               "n": len(picks)}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())