#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多头排列选股探针：读 unified_screener 两段产物。

    python3 unified_screener_probe.py --dir <case/unified_screener> [--top 5]

优先读 CSV（`outputs/*成长股筛选结果.csv`，结构化），拿不到再解析 md
（`outputs/股票筛选/<date>_多头排列Top20.md`，表格按行取 6 位代码）。
两段都没文件时 ok:false 并列出探过的路径。
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sys
from pathlib import Path

CODE_RE = re.compile(r"\b(\d{6})\b")


def norm(code: str) -> str:
    c = str(code or "").strip()
    if c.isdigit() and len(c) == 6:
        return c + (".SH" if c[0] in "69" else ".SZ" if c[0] in "03" else ".BJ")
    return c


def from_csv(paths, top):
    for p in paths[-1:]:
        rows = []
        with open(p, encoding="utf-8-sig", newline="") as fh:
            r = csv.DictReader(fh)
            for i, row in enumerate(r, 1):
                code = norm(row.get("代码") or row.get("code") or row.get("股票代码") or "")
                if not code:
                    continue
                rows.append({"code": code, "name": row.get("名称") or row.get("name") or "",
                             "rank": i, "score": row.get("综合评分") or row.get("score"),
                             "reason": row.get("入选理由") or row.get("reason") or "成长股筛选",
                             "evidence": {"tags": ["成长股"], "source_csv": str(p)}})
                if len(rows) >= top:
                    break
        if rows:
            return rows, str(p)
    return [], ""


def from_md(paths, top):
    for p in paths[-1:]:
        rows = []
        for line in open(p, encoding="utf-8"):
            m = CODE_RE.search(line)
            if not m or not line.strip().startswith("|"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            name = next((c for c in cells if not CODE_RE.search(c) and c and not c.isdigit()), "")
            rows.append({"code": norm(m.group(1)), "name": name, "rank": len(rows) + 1,
                         "score": None, "reason": "多头排列 Top20（md 表格，字段有限）",
                         "evidence": {"tags": ["多头排列"], "source_md": str(p)}})
            if len(rows) >= top:
                break
        if rows:
            return rows, str(p)
    return [], ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("SCREENER_DIR", ""))
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args(argv)
    if not a.dir or not Path(a.dir).is_dir():
        print(json.dumps({"ok": False, "seat": "unified_screener",
                          "reason": "没给或找不到 case 目录：%r" % a.dir}, ensure_ascii=False))
        return 0
    root = Path(a.dir)
    csvs = sorted(glob.glob(str(root / "outputs" / "*成长股筛选结果.csv"))) + \
        sorted(glob.glob(str(root / "**" / "*成长股筛选结果.csv"), recursive=True))
    mds = sorted(glob.glob(str(root / "outputs" / "股票筛选" / "*_多头排列Top20.md"))) + \
        sorted(glob.glob(str(root / "**" / "*_多头排列Top20.md"), recursive=True))
    top = max(1, a.top)
    picks, src = from_csv(csvs, top)
    if not picks:
        picks, src = from_md(mds, top)
    if not picks:
        print(json.dumps({"ok": False, "seat": "unified_screener",
                          "reason": "没找到产物；探过：%s" % (csvs[-1:] + mds[-1:] or ["outputs/ 下无文件"])},
                         ensure_ascii=False))
        return 0
    m = re.search(r"(\d{8})", Path(src).name)
    asof = "%s-%s-%s" % (m.group(1)[:4], m.group(1)[4:6], m.group(1)[6:8]) if m else ""
    print(json.dumps({"ok": True, "seat": "unified_screener", "as_of": asof, "picks": picks,
                      "meta": {"source": src, "title": "多头排列选股", "cadence": "daily",
                               "note": "S1 多头排列 + S2 成长股两段，取先有产物的一段",
                               "n": len(picks)}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())