#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""估值分位探针：PE(TTM) / PB 的近五年分位（只作加减分，不作否决）。

    python3 valuation_pct_probe.py --codes 300502.SZ,600549.SH --top 15
    python3 valuation_pct_probe.py --from-pool /tmp/pick_guard.json

数据源：`ak.stock_zh_valuation_baidu(symbol, indicator, period="近五年")`，
返回逐日序列（date/value），分位 = 当前值在近五年样本中的百分位。

为什么只作加减分
----------------
分位高 ≠ 不能买。成长股可以长期停在高分位，周期股可以在低分位继续跌；
它回答的是「相对自己过去五年贵不贵」，不回答「接下来涨不涨」。
所以本探针只输出数值与一句判断，**不进 judge 的否决链**。
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _ts(code: str) -> str:
    c = str(code or "").strip()
    if c.isdigit() and len(c) == 6:
        return c + (".SH" if c[0] in "69" else ".SZ" if c[0] in "03" else ".BJ")
    return c.upper()


def _pct(series, cur) -> float | None:
    vals = [v for v in series if v is not None]
    if not vals or cur is None:
        return None
    below = sum(1 for v in vals if v <= cur)
    return round(below / len(vals) * 100, 1)


def fetch(symbol: str, with_pb: bool = False) -> dict:
    import akshare as ak
    out = {"pe_ttm": None, "pe_pct5y": None, "pb": None, "pb_pct5y": None, "samples": 0}
    inds = [("市盈率(TTM)", "pe_ttm", "pe_pct5y")]
    if with_pb:
        inds.append(("市净率", "pb", "pb_pct5y"))
    for ind, cur_key, pct_key in inds:
        try:
            df = ak.stock_zh_valuation_baidu(symbol=symbol, indicator=ind, period="近五年")
            if df is None or df.empty:
                continue
            vals = [float(x) for x in df["value"].tolist() if x == x]
            cur = vals[-1] if vals else None
            out[cur_key] = round(cur, 2) if cur is not None else None
            out[pct_key] = _pct(vals, cur)
            out["samples"] = max(out["samples"], len(vals))
        except Exception as exc:                     # 单个指标失败不影响另一个
            out.setdefault("errors", []).append("%s: %s" % (ind, str(exc)[:60]))
    return out


def judge_text(v: dict) -> str:
    pe, pp = v.get("pe_ttm"), v.get("pe_pct5y")
    pb, bp = v.get("pb"), v.get("pb_pct5y")
    bits = []
    if pe is not None and pp is not None:
        tag = "偏贵" if pp >= 80 else ("偏便宜" if pp <= 30 else "中性")
        bits.append("PE(TTM) %.1f（近5年 %.0f%% 分位，%s）" % (pe, pp, tag))
    if pb is not None and bp is not None:
        bits.append("PB %.2f（%.0f%% 分位）" % (pb, bp))
    return "；".join(bits) or "无估值分位数据"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="")
    ap.add_argument("--from-pool", default="")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--pb", action="store_true", help="同时拉市净率分位（更慢，易限流）")
    a = ap.parse_args(argv)

    codes = [c for c in (a.codes or "").split(",") if c.strip()]
    if not codes and a.from_pool:
        data = json.load(open(a.from_pool, encoding="utf-8"))
        codes = [r.get("code") for r in (data.get("pool") or []) if r.get("code")]
    codes = [_ts(c) for c in codes][: max(1, a.top)]
    if not codes:
        print(json.dumps({"ok": False, "seat": "valuation_pct",
                          "reason": "没有代码：用 --codes 或 --from-pool"}, ensure_ascii=False))
        return 0

    picks, errors = [], []
    for code in codes:
        try:
            v = fetch(code.split(".")[0], with_pb=a.pb)
        except Exception as exc:
            errors.append({"code": code, "error": "%s: %s" % (type(exc).__name__, str(exc)[:80])})
            continue
        if v.get("pe_pct5y") is None and v.get("pb_pct5y") is None:
            errors.append({"code": code, "error": "两个指标都没取到"})
            continue
        picks.append({"code": code, "name": "", "rank": len(picks) + 1,
                      "score": v.get("pe_pct5y"), "reason": judge_text(v),
                      "evidence": {"val": v, "tags": ["估值分位"], "direction": "long"}})

    print(json.dumps({"ok": bool(picks), "seat": "valuation_pct", "as_of": "",
                      "picks": picks,
                      "meta": {"source": "akshare stock_zh_valuation_baidu（近五年）",
                               "title": "估值分位（PE/PB 近五年）", "cadence": "daily",
                               "note": "只作加减分，不进否决链；%d 只取不到" % len(errors),
                               "n": len(picks), "errors": errors}},
                     ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())