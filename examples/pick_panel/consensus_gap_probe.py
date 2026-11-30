#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""预期差（consensus_gap）probe：一条命令、stdout 一个统一选股 JSON。

只**搬运与归一**，不改打分算法：直接读 consensus_gap 的落盘产物
（`out/stock_top.csv` / `out/industry_top.csv` / `out/summary.json`），
把行业与个股两档压成同一份 picks（行业分挂进 evidence / meta）。

用法：
    python3 consensus_gap_probe.py --dir <consensus_gap 目录> [--top 5]
    CG_DIR=<consensus_gap 目录> python3 consensus_gap_probe.py

输出（stdout，JSON）：
    {"ok": true, "seat": "consensus_gap", "as_of": "2026-11-29",
     "picks": [{"code", "name", "rank", "score", "reason", "evidence"}],
     "meta": {"source", "top_industry", "coverage", "listed", "chain"}}
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

DEFAULT_DIR = os.environ.get("CG_DIR") or os.environ.get("CONSENSUS_GAP_DIR") or ""


def ts_code(code: str) -> str:
    """6 位代码补交易所后缀，方便与其它席位（300761.SZ 这种）对齐去重。"""
    code = str(code or "").strip()
    if "." in code or not code.isdigit() or len(code) != 6:
        return code
    if code[0] in "69":
        return code + ".SH"
    if code[0] in "03":
        return code + ".SZ"
    if code[0] in "48":
        return code + ".BJ"
    return code


def _num(val, default=None):
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if out == out else default


def read_csv(path: Path) -> list:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return [row for row in csv.DictReader(fh) if row.get("code") or row.get("industry")]


def load_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError:
        return {}


def build(dir_path: Path, top: int) -> dict:
    out_dir = dir_path / "out"
    summary = load_json(out_dir / "summary.json")
    stocks = read_csv(out_dir / "stock_top.csv")
    inds = read_csv(out_dir / "industry_top.csv")
    ind_score = {str(r.get("industry") or ""): _num(r.get("score")) or 0.0 for r in inds}

    picks, seen = [], set()
    for row in sorted(stocks, key=lambda r: -(_num(r.get("score")) or -1e9)):
        raw = str(row.get("code") or "").strip()
        code = ts_code(raw)
        if not code or code in seen or len(picks) >= max(1, int(top)):
            continue
        seen.add(code)
        industry = str(row.get("industry") or "")
        ev = {"raw_code": raw, "industry": industry,
              "industry_score": round(ind_score.get(industry, 0.0), 3),
              "rev_1m_pct": _num(row.get("rev_1m_pct")),
              "eps_growth_next": _num(row.get("eps_growth_next")),
              "forward_pe": _num(row.get("forward_pe")),
              "pe_ttm": _num(row.get("pe_ttm")), "org_num": _num(row.get("org_num")),
              "space_resid": _num(row.get("space_resid")), "ret60": _num(row.get("ret60"))}
        bits = [f"行业「{industry}」"]
        if ev["rev_1m_pct"] is not None:
            bits.append(f"较上月修正 {ev['rev_1m_pct']:+.1f}%")
        if ev["eps_growth_next"] is not None:
            bits.append(f"次年增速 {ev['eps_growth_next']:.0f}%")
        if ev["org_num"] is not None:
            bits.append(f"覆盖 {int(ev['org_num'])} 家")
        if ev["ret60"] is not None:
            bits.append(f"60日 {ev['ret60']:+.1f}%")
        picks.append({"code": code, "name": str(row.get("name") or ""),
                      "rank": len(picks) + 1, "score": _num(row.get("score")),
                      "reason": "；".join(bits), "evidence": ev})

    top_inds = []
    for row in sorted(inds, key=lambda r: -(_num(r.get("score")) or -1e9))[:5]:
        top_inds.append({"industry": str(row.get("industry") or ""),
                         "score": _num(row.get("score")),
                         "up_ratio": _num(row.get("up_ratio")),
                         "rev_med": _num(row.get("rev_med")),
                         "growth_med": _num(row.get("growth_med")),
                         "space_resid_med": _num(row.get("space_resid_med")),
                         "ret_med": _num(row.get("ret_med"))})
    return {"picks": picks, "summary": summary, "top_industry": top_inds}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="预期差（consensus_gap）→ stdout JSON")
    ap.add_argument("--dir", default=DEFAULT_DIR, help="consensus_gap 目录（含 out/）")
    ap.add_argument("--top", type=int, default=5, help="最多几只，默认 5")
    a = ap.parse_args(argv)

    if not a.dir:
        print(json.dumps({"ok": False, "seat": "consensus_gap",
                          "reason": "未给目录：用 --dir 或设 CG_DIR（指向 case/consensus_gap）"},
                         ensure_ascii=False))
        return 0
    dir_path = Path(a.dir)
    got = build(dir_path, a.top)
    picks = got["picks"]
    summary = got["summary"]
    out = {"ok": bool(picks), "seat": "consensus_gap",
           "as_of": str(summary.get("as_of") or ""), "picks": picks,
           "meta": {"source": str((dir_path / "out").resolve()),
                    "top_industry": got["top_industry"],
                    "coverage": summary.get("coverage") or {},
                    "source_chain": [c.get("source") for c in (summary.get("chain") or [])
                                     if isinstance(c, dict)],
                    "listed": len(picks)}}
    if not picks:
        out["reason"] = "out/stock_top.csv 为空或无达标个股（先跑 consensus_gap.py）"
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())