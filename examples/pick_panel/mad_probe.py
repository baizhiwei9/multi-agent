#!/usr/bin/env python3
"""MAD 周选股 probe：一条命令、stdout 一个统一选股 JSON。

为什么要有这一层
----------------
`weekly_screen.py` 的产物是给「出图 + 飞书推送」用的（`weekly_out/report_data.json`
+ 几张 png）。技能 `exec.cmd` 要的是 **stdout 上的 JSON**，所以这里只做搬运与归一：
不改筛选算法、不重排、不出图、不推送。

用法：
    python3 mad_probe.py --ws <MAD 工作区>            # 取全部合格股
    python3 mad_probe.py --ws ... --top 5             # 只留前 5 只

输出（stdout，JSON）：
    {"ok": true, "seat": "mad", "as_of": "20261127",
     "picks": [{"code", "name", "rank", "score", "reason", "evidence"}],
     "meta": {"source": "...", "qualified": 65, "listed": 5}}

取不到数只回 `{"ok": false, "reason": ...}`，**不编造名单**。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

#: 默认工作区：部署时用 MAD_WS 指向（本仓不写死私有路径）
DEFAULT_WS = os.environ.get("MAD_WS") or os.environ.get("MAD_WORKSPACE") or ""


def load_report(ws: Path) -> dict:
    """读 weekly_out/report_data.json（weekly_screen.py 第 [9] 步落的盘）。"""
    path = ws / "weekly_out" / "report_data.json"
    if not path.is_file():
        raise FileNotFoundError(f"没有 {path}（先跑 weekly_screen.py --no-fetch）")
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _num(val, default=None):
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if out == out else default          # 过滤 NaN


def build_picks(report: dict, top: int) -> list:
    """qualified 的顺序就是筛选后的顺序，不重排；score 只把 PEG 单调映射成 0~1。"""
    rows = report.get("qualified") or []
    picks = []
    for idx, row in enumerate(rows[: max(1, int(top))], start=1):
        peg = _num(row.get("PEG"))
        pe = _num(row.get("PE_TTM"))
        growth = _num(row.get("增速2027"))
        hit = str(row.get("命中") or "")
        score = (1.0 / (1.0 + max(peg, 0.0))) if peg is not None else 0.0
        reason = "命中：" + (hit or "未标") + (
            f"；PEG {peg:.2f}" if peg is not None else "；PEG 缺")
        if growth is not None:
            reason += f"；2027 增速 {growth:.1f}%"
        picks.append({
            "code": str(row.get("ts_code") or ""),
            "name": str(row.get("名称") or ""),
            "rank": idx,
            "score": round(float(score), 4),
            "reason": reason,
            "evidence": {"peg": peg, "pe_ttm": pe, "growth_2027": growth,
                         "inst_count": _num(row.get("机构数")), "hit": hit},
        })
    return picks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="MAD 周选股 → stdout JSON")
    ap.add_argument("--ws", default=DEFAULT_WS, help="MAD 工作区（含 weekly_out/）")
    ap.add_argument("--top", type=int, default=5, help="最多留几只，默认 5")
    args = ap.parse_args(argv)

    if not args.ws:
        print(json.dumps({"ok": False, "seat": "mad",
                          "reason": "未给工作区：用 --ws 或设 MAD_WS"},
                         ensure_ascii=False))
        return 0
    try:
        report = load_report(Path(args.ws))
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "seat": "mad",
                          "reason": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 0

    picks = build_picks(report, args.top)
    out = {"ok": bool(picks), "seat": "mad", "as_of": str(report.get("as_of") or ""),
           "picks": picks,
           "meta": {"source": str(Path(args.ws) / "weekly_out" / "report_data.json"),
                    "qualified": len(report.get("qualified") or []),
                    "listed": len(picks)}}
    if not picks:
        out["reason"] = "report_data.json 里 qualified 为空（当日无合格股，不是程序故障）"
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())