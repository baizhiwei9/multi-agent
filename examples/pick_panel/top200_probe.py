#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""涨幅 Top200 探针：读 `<dir>/<date>_top200_data.json`（旧产物为 200 条带 chg）。

    python3 top200_probe.py --dir <case/top200_concept> [--top 5]

⚠️ 该算法原本叫「概念」Top200，产物里却是 `code/ts_code/name/chg` 的个股结构，
所以本探针按**个股**输出，`tags` 标「涨幅Top200」，不做概念归属猜测。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path


def norm(code: str, ts: str = "") -> str:
    if ts:
        return str(ts).upper()
    c = str(code or "").strip()
    if c.isdigit() and len(c) == 6:
        return c + (".SH" if c[0] in "69" else ".SZ" if c[0] in "03" else ".BJ")
    return c


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("TOP200_DIR", ""))
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args(argv)
    if not a.dir or not Path(a.dir).is_dir():
        print(json.dumps({"ok": False, "seat": "top200",
                          "reason": "没给或找不到目录：%r" % a.dir}, ensure_ascii=False))
        return 0
    files = sorted(glob.glob(str(Path(a.dir) / "*_top200_data.json")))
    if not files:
        print(json.dumps({"ok": False, "seat": "top200",
                          "reason": "%s 下没有 *_top200_data.json" % a.dir}, ensure_ascii=False))
        return 0
    path = files[-1]
    rows = json.load(open(path, encoding="utf-8"))
    rows = rows if isinstance(rows, list) else rows.get("rows") or []
    rows.sort(key=lambda r: -(r.get("chg") or 0))
    picks = []
    for i, r in enumerate(rows[: max(1, a.top)], 1):
        picks.append({"code": norm(r.get("code"), r.get("ts_code")), "name": r.get("name") or "",
                      "rank": i, "score": r.get("chg"),
                      "reason": "区间涨幅 %+.1f%%（%s→%s）；%s" % (
                          r.get("chg") or 0, r.get("start_date") or "?", r.get("end_date") or "?",
                          r.get("category") or ""),
                      "evidence": {"tags": ["涨幅Top200"], "direction": "long",
                                   "category": r.get("category"), "start": r.get("start_date"),
                                   "end": r.get("end_date")}})
    print(json.dumps({"ok": bool(picks), "seat": "top200",
                      "as_of": str(Path(path).name[:8]), "picks": picks,
                      "meta": {"source": path, "title": "涨幅 Top200", "cadence": "daily",
                               "note": "按区间涨幅排序；产物无行业与结构字段",
                               "n": len(picks)}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())