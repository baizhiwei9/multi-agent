#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基本面（财务质量）探针：AKShare 财报 → 统一面板 JSON。

    python3 fundamental_probe.py --codes 600549.SH,300450.SZ --top 15
    python3 fundamental_probe.py --from-pool /tmp/pick_judge.json --top 15

数据源：`ak.stock_financial_abstract`（东财财务摘要，宽表：行=指标，列=报告期）。
只算**财务质量与财务健康**，不重复估值（PE/PEG 归各选股席）：

    rev_yoy      营业总收入 同比（同期比，消除累计口径差）
    np_yoy       归母净利润 同比
    gross_margin 毛利率（当期累计）
    net_margin   销售净利率
    roe          净资产收益率（累计，未年化，report_period 里注明）
    ocf_to_np    经营现金流量净额 / 净利润（盈利质量）
    debt_ratio   资产负债率
    goodwill_pct 商誉 / 净资产

取每只票**自己的最新报告期**，不强行对齐（对齐会拿到空列）；`as_of` 用报告期，
与行情席的交易日不同源，跨席比较时按 `report_period` 标注。
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _f(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _ts(code: str) -> str:
    c = str(code or "").strip()
    if c.isdigit() and len(c) == 6:
        return c + (".SH" if c[0] in "69" else ".SZ" if c[0] in "03" else ".BJ")
    return c.upper()


def _sym(ts: str) -> str:
    return str(ts).split(".")[0]


def fetch(symbol: str) -> dict:
    import akshare as ak
    df = ak.stock_financial_abstract(symbol=symbol)
    if df is None or df.empty:
        raise ValueError("财务摘要为空")
    cols = [c for c in df.columns if str(c).isdigit() and len(str(c)) == 8]
    cols.sort(reverse=True)
    if not cols:
        raise ValueError("没有报告期列")
    latest = cols[0]
    # 年报期（最近一个 12-31）：盈利质量用年报口径，避免 Q3 累计现金流的季节性误判
    annual = next((c for c in cols if str(c)[4:] == "1231"), None)
    # 同期比：同月同日、上一年
    yoy_col = None
    want = str(latest)[4:]
    for c in cols[1:]:
        if str(c)[4:] == want:
            yoy_col = c
            break

    idx = {}
    for _, row in df.iterrows():
        name = str(row.get("指标") or "").strip()
        if name and name not in idx:
            idx[name] = row

    def g(name, col):
        row = idx.get(name)
        return _f(row.get(col)) if row is not None and col else None

    cur = {k: g(k, latest) for k in
           ("营业总收入", "归母净利润", "净利润", "经营现金流量净额",
            "毛利率", "销售净利率", "净资产收益率(ROE)", "资产负债率",
            "股东权益合计(净资产)", "商誉")}
    prev = {k: g(k, yoy_col) for k in ("营业总收入", "归母净利润")}

    def yoy(a, b):
        if a is None or b in (None, 0):
            return None
        return round((a / b - 1) * 100, 2)

    ocf, np_ = cur["经营现金流量净额"], cur["净利润"]
    ann = {k: g(k, annual) for k in ("经营现金流量净额", "净利润")} if annual else {}
    return {
        "report_period": str(latest),
        "yoy_period": str(yoy_col) if yoy_col else "",
        "rev_yoy": yoy(cur["营业总收入"], prev["营业总收入"]),
        "np_yoy": yoy(cur["归母净利润"], prev["归母净利润"]),
        "gross_margin": round(cur["毛利率"], 2) if cur["毛利率"] is not None else None,
        "net_margin": round(cur["销售净利率"], 2) if cur["销售净利率"] is not None else None,
        "roe": round(cur["净资产收益率(ROE)"], 2) if cur["净资产收益率(ROE)"] is not None else None,
        # 当期累计口径：只用于展示，不参与判定（Q3 累计现金流季节性太强）
        "ocf_to_np_ytd": round(ocf / np_, 2) if (ocf is not None and np_) else None,
        # 年报口径：盈利质量的判定依据
        "ocf_to_np_annual": (round(ann["经营现金流量净额"] / ann["净利润"], 2)
                             if ann.get("净利润") and ann.get("经营现金流量净额") is not None else None),
        "annual_period": str(annual) if annual else "",
        "debt_ratio": round(cur["资产负债率"], 2) if cur["资产负债率"] is not None else None,
        "goodwill_pct": (round(cur["商誉"] / cur["股东权益合计(净资产)"] * 100, 2)
                         if cur["商誉"] is not None and cur["股东权益合计(净资产)"] else None),
        "rev": cur["营业总收入"], "np": cur["净利润"], "ocf": ocf,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔的代码")
    ap.add_argument("--from-pool", default="", help="面板 JSON（读 pool[].code）")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--retries", type=int, default=2)
    a = ap.parse_args(argv)

    codes = [c for c in (a.codes or "").split(",") if c.strip()]
    if not codes and a.from_pool:
        data = json.load(open(a.from_pool, encoding="utf-8"))
        codes = [r.get("code") for r in (data.get("pool") or []) if r.get("code")]
    codes = [_ts(c) for c in codes][: max(1, a.top)]
    if not codes:
        print(json.dumps({"ok": False, "seat": "fundamental",
                          "reason": "没有代码：用 --codes 或 --from-pool"}, ensure_ascii=False))
        return 0

    picks, errors = [], []
    for i, code in enumerate(codes, 1):
        got, last_err = None, ""
        for _ in range(max(1, a.retries + 1)):
            try:
                got = fetch(_sym(code))
                break
            except Exception as exc:            # 网络/空数据都重试一次
                last_err = "%s: %s" % (type(exc).__name__, str(exc)[:80])
        if not got:
            errors.append({"code": code, "error": last_err})
            continue
        reason = "报告期 %s｜营收 %s%%｜净利 %s%%｜ROE %s｜毛利 %s%%｜年报OCF/净利 %s" % (
            got["report_period"],
            "-" if got["rev_yoy"] is None else "%+.1f" % got["rev_yoy"],
            "-" if got["np_yoy"] is None else "%+.1f" % got["np_yoy"],
            got["roe"], got["gross_margin"],
            "-" if got.get("ocf_to_np_annual") is None else got["ocf_to_np_annual"])
        picks.append({"code": code, "name": "", "rank": len(picks) + 1,
                      "score": got["roe"], "reason": reason,
                      "evidence": {"fund": got, "tags": ["财报"],
                                   "direction": "long"}})

    out = {"ok": bool(picks), "seat": "fundamental",
           "as_of": (picks[0]["evidence"]["fund"]["report_period"] if picks else ""),
           "picks": picks,
           "meta": {"source": "akshare stock_financial_abstract",
                    "title": "基本面·财务质量", "cadence": "daily",
                    "note": "报告期各自的最近一期；ROE 为累计未年化；%d 只取不到" % len(errors),
                    "n": len(picks), "errors": errors}}
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())