#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股市收评 · 三段式生成器（取数 → 评分 → 渲染）

为什么切成三段而不是一个大脚本
--------------------------------
一份收评里的「读数」和「判断」来源完全不同：
  · collect：纯取数，口径必须钉死（tushare 代理、申万一级、同花顺 885/886）
  · risk   ：纯计算，口径钉在 data_hub/risk（14 因子 / 三层权重 / 四档 / 红灯）
  · render ：只做排版与编号，不产生新数字
三段各自落 JSON，任何一段坏了都能单独重跑、单独复核，不会互相污染；
multi-agent 编排时也正好一章一个 worker，最后统一由 render 编号。

用法
----
    python scripts/stock_review.py all    --date 20261210 --out-dir out
    python scripts/stock_review.py collect --date 20261210 --out-dir out
    python scripts/stock_review.py risk   --date 20261210 --out-dir out
    python scripts/stock_review.py render --date 20261210 --out-dir out

依赖：datahub-multi-tier（data_hub.core.tushare_config / data_hub.risk / 申万与同花顺采集器）。
找不到 data_hub 时用 --dh-root 指定，或设环境变量 DH_ROOT。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

# ── data_hub 定位 ──────────────────────────────────────────────
DH_CANDIDATES = (
    os.environ.get("DH_ROOT"),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../../projects/AnchorStructor/datahub-multi-tier")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../datahub-multi-tier")),
    os.path.expanduser("~/AnchorStructor/datahub-multi-tier"),
)

#: 汇金口径的 12 只宽基 ETF（名单可换，换了要在报告附录里写明）
ETF_POOL = ["510300.SH", "510050.SH", "510500.SH", "159919.SZ", "159915.SZ", "588000.SH",
            "512100.SH", "159845.SZ", "159922.SZ", "510310.SH", "510330.SH", "588080.SH"]

#: 原报告表 12-5「六条红线」——点位/资金阈值型，与 data_hub.risk 的估值/广度型并列
RED6_SPEC = [
    ("上证连续 2 日 <3,600", 3600.0, "index", "000001.SH", "降至 3.0 成，等 3,540"),
    ("沪深 300 连续 2 日 <3,950", 3950.0, "index", "000300.SH", "核心宽基减 0.1 成"),
    ("汇金单日净赎回 >100 亿", -100.0, "huijin", None, "减 0.1 核心宽基"),
    ("两融单日流出 >200 亿", -200.0, "margin", None, "不加仓、不抄底"),
    ("成交额连续 2 日 <14,590 亿", 14590.0, "amount", None, "权益降至 3.0 成"),
    ("消费 ETF 收盘 <MA20", None, "cons_etf", "159928.SZ", "消费减 0.1，总仓位回 3.2"),
]

IDX_MAP = {"000001.SH": "上证指数", "399001.SZ": "深证成指", "399006.SZ": "创业板指",
           "000688.SH": "科创50", "000300.SH": "沪深300", "000905.SH": "中证500",
           "000852.SH": "中证1000"}


def resolve_dh_root(explicit: Optional[str] = None) -> str:
    for c in ([explicit] if explicit else []) + list(DH_CANDIDATES):
        if c and os.path.isdir(os.path.join(c, "data_hub")):
            return os.path.abspath(c)
    raise SystemExit("找不到 datahub-multi-tier，请用 --dh-root 指定")


def add_path(root: str) -> None:
    if root not in sys.path:
        sys.path.insert(0, root)


def get_pro(root: str):
    add_path(root)
    from data_hub.core.tushare_config import get_tushare_pro
    return get_tushare_pro(use_proxy=True)


def _prev_trade_date(pro, date: str) -> str:
    cal = pro.trade_cal(exchange="SSE", start_date="20260101", end_date="20261231", is_open="1")
    ds = sorted(cal.cal_date.astype(str).tolist())
    older = [d for d in ds if d < date]
    return older[-1] if older else date


def _yi(x, scale=1e5):
    return round(float(x) / scale, 1)


# ── collect ───────────────────────────────────────────────────
def cmd_collect(args) -> str:
    root = resolve_dh_root(args.dh_root)
    pro = get_pro(root)
    D = args.date
    prev = _prev_trade_date(pro, D)
    out: Dict[str, Any] = {"date": D, "prev_trade_date": prev}

    # 1) 逐股行情 → 涨跌家数 / 成交额
    daily = pro.daily(trade_date=D)
    out["market"] = {
        "n": int(len(daily)),
        "up": int((daily.pct_chg > 0).sum()),
        "down": int((daily.pct_chg < 0).sum()),
        "flat": int((daily.pct_chg == 0).sum()),
        "amount_yi": round(float(daily.amount.sum()) / 1e5, 1),
        "median_pct": round(float(daily.pct_chg.median()), 2),
    }

    # 2) 涨跌停（收盘价触及涨跌停价，自算；不用 limit_list_d，它常缺当日）
    lim = pro.stk_limit(trade_date=D).merge(daily[["ts_code", "close"]], on="ts_code", how="inner")
    out["limit"] = {
        "up_limit": int((lim.close >= lim.up_limit - 1e-6).sum()),
        "down_limit": int((lim.close <= lim.down_limit + 1e-6).sum()),
    }

    # 3) 七大指数 + 250 日量能分位
    idx = {}
    for code, name in IDX_MAP.items():
        h = pro.index_daily(ts_code=code, start_date=(datetime.strptime(D, "%Y%m%d") - timedelta(days=420)).strftime("%Y%m%d"), end_date=D)
        if h is None or len(h) == 0:
            continue
        h = h.sort_values("trade_date")
        last = h.iloc[-1]
        amt = h["amount"]
        idx[name] = {"close": round(float(last.close), 2), "pct": round(float(last.pct_chg), 2),
                     "amount_yi": _yi(last.amount),
                     "amt_pct_250": round(float((amt <= last.amount).mean() * 100), 1),
                     "amt_median_250": _yi(amt.median())}
    out["index"] = idx

    # 4) 两融（T+1）
    try:
        m = pro.margin(trade_date=prev)
        out["margin"] = {"as_of": prev, "rows": int(len(m)),
                         "total_yi": round(float(m.rzye.sum() + m.rqye.sum()) / 1e8, 2)}
        m2 = pro.margin(trade_date=_prev_trade_date(pro, prev))
        out["margin"]["prev_total_yi"] = round(float(m2.rzye.sum() + m2.rqye.sum()) / 1e8, 2)
        out["margin"]["chg_yi"] = round(out["margin"]["total_yi"] - out["margin"]["prev_total_yi"], 2)
    except Exception as e:                                     # noqa: BLE001
        out["margin"] = {"error": f"{type(e).__name__}: {e}"}

    # 5) 汇金 12 只 ETF 净申购（份额差 × 收盘）
    try:
        fs_now, fs_prev = pro.fund_share(trade_date=prev), pro.fund_share(trade_date=_prev_trade_date(pro, prev))
        s_now = dict(zip(fs_now.ts_code, fs_now.fd_share.astype(float)))
        s_prev = dict(zip(fs_prev.ts_code, fs_prev.fd_share.astype(float)))
        detail, net = [], 0.0
        for c in ETF_POOL:
            if c not in s_now or c not in s_prev:
                continue
            px = pro.fund_daily(ts_code=c, start_date=prev, end_date=prev)
            close = float(px.close.iloc[0]) if len(px) else 0.0
            dshare = s_now[c] - s_prev[c]
            amt_yi = dshare * 1e4 * close / 1e8
            net += amt_yi
            detail.append({"code": c, "dshare_wan": round(dshare, 1), "amt_yi": round(amt_yi, 3)})
        out["etf_net"] = {"net_yi": round(net, 2), "detail": detail, "pool": ETF_POOL}
    except Exception as e:                                     # noqa: BLE001
        out["etf_net"] = {"error": f"{type(e).__name__}: {e}"}

    # 6) 估值
    try:
        vb = pro.index_dailybasic(trade_date=D, fields="ts_code,pe_ttm,pb")
        out["valuation"] = {r.ts_code: {"pe": round(float(r.pe_ttm), 2), "pb": round(float(r.pb), 3)}
                            for r in vb.itertuples() if r.ts_code in IDX_MAP}
    except Exception as e:                                     # noqa: BLE001
        out["valuation"] = {"error": f"{type(e).__name__}: {e}"}

    # 7) 行业（申万一级 31）与概念（同花顺 885/886）——不依赖 sector_heatmap，任何版本都能跑
    try:
        from data_hub.collectors.stocks.sw_index_daily import get_sw_daily_by_date
        from data_hub.collectors.stocks.sw_industry import get_sw_l1
        sw = get_sw_daily_by_date(D)
        l1 = get_sw_l1()
        keep = {str(c)[:6] for c in l1["sw_code"]}
        sw = sw[sw["ts_code"].astype(str).str[:6].isin(keep)]
        s = sw[["name", "pct_change"]].dropna().sort_values("pct_change", ascending=False)
        out["industry"] = {"rows": int(len(s)),
                           "top": [[r.name, round(float(r.pct_change), 2)] for r in s.head(10).itertuples()],
                           "bottom": [[r.name, round(float(r.pct_change), 2)] for r in s.tail(10).iloc[::-1].itertuples()],
                           "source": "申万一级 31（akshare index_hist_sw + get_sw_l1 名单）"}
    except Exception as e:                                     # noqa: BLE001
        out["industry"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        idxn = pro.ths_index(exchange="A", type="N")
        keep = idxn[idxn.ts_code.astype(str).str.match(r"^(885|886)")]
        nm = dict(zip(keep.ts_code.astype(str), keep.name.astype(str)))
        day = pro.ths_daily(trade_date=D)
        day = day[day.ts_code.astype(str).isin(nm)].copy()
        close = pd.to_numeric(day.get("close"), errors="coerce")
        pre = pd.to_numeric(day.get("pre_close"), errors="coerce")
        api = pd.to_numeric(day.get("pct_change"), errors="coerce")
        calc = ((close / pre.where(pre > 0)) - 1.0) * 100.0
        pct = calc.where((calc - api).abs() <= 0.01, api)      # 自算与接口一致性防线
        day["pct"] = pct
        day["nm"] = day.ts_code.map(nm)
        s = day[["nm", "pct"]].dropna().sort_values("pct", ascending=False)
        n_neg = int((s.pct < 0).sum())
        out["concept"] = {"rows": int(len(s)), "n_neg": n_neg,
                          "top": [[r.nm, round(float(r.pct), 2)] for r in s.head(10).itertuples()],
                          "bottom": [[r.nm, round(float(r.pct), 2)] for r in s.tail(10).iloc[::-1].itertuples()],
                          "source": "同花顺 885/886（ths_index + ths_daily，自算 close/pre_close 交叉校验）"}
    except Exception as e:                                     # noqa: BLE001
        out["concept"] = {"error": f"{type(e).__name__}: {e}"}

    # 8) 机构观点（东财研报：策略 + 个股）
    begin = (datetime.strptime(D, "%Y%m%d") - timedelta(days=10)).strftime("%Y-%m-%d")
    end = f"{D[:4]}-{D[4:6]}-{D[6:]}"
    out["views"] = _fetch_views(begin, end)

    path = os.path.join(args.out_dir, f"collect_{D}.json")
    os.makedirs(args.out_dir, exist_ok=True)
    json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=str)
    print(f"[collect] {path}")
    return path


EM_H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0 Safari/537.36",
        "Referer": "https://data.eastmoney.com/report/"}
BIG_ORGS = ("中信", "中金", "华泰", "国泰", "海通", "建投", "申万", "招商", "广发", "兴业",
            "银河", "光大", "东方", "长江", "天风")


def _em(url: str, params: dict) -> dict:
    q = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{q}", headers=EM_H)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _fetch_views(begin: str, end: str) -> Dict[str, List[dict]]:
    strategy, reports = [], []
    try:
        js = _em("https://reportapi.eastmoney.com/report/jg",
                 {"pageSize": "50", "pageNo": "1", "beginTime": begin, "endTime": end})
        for rec in (js.get("data") or [])[:80]:
            org = rec.get("orgSName") or ""
            if any(k in org for k in BIG_ORGS):
                strategy.append({"org": org, "date": (rec.get("publishDate") or "")[:10],
                                 "title": rec.get("title") or ""})
        strategy = strategy[:10]
    except Exception:                                          # noqa: BLE001
        pass
    try:
        js = _em("https://reportapi.eastmoney.com/report/list",
                 {"industryCode": "*", "pageSize": "50", "industry": "*", "rating": "",
                  "ratingChange": "", "beginTime": begin, "endTime": end,
                  "pageNo": "1", "fields": "", "qType": "0"})
        for rec in (js.get("data") or [])[:8]:
            reports.append({"org": rec.get("orgSName") or "", "stock": rec.get("stockName") or "—",
                            "rating": rec.get("emRatingName") or "—",
                            "tp": rec.get("indvAimPriceT"), "title": rec.get("title") or ""})
    except Exception:                                          # noqa: BLE001
        pass
    return {"strategy": strategy, "reports": reports}


# ── risk ──────────────────────────────────────────────────────
def cmd_risk(args) -> str:
    root = resolve_dh_root(args.dh_root)
    add_path(root)
    D = args.date
    res: Dict[str, Any] = {"date": D}
    try:
        from data_hub.risk import market_risk_score
        s = market_risk_score(D)
        cov = s.get("coverage") or {}
        raw, avail = cov.get("raw"), cov.get("available") or 0
        total = s.get("total")
        if total is None and raw is not None and avail:
            total = round(float(raw) / float(avail) * 100, 1)   # 缺失项不硬算 0 分，按可评权重归一
        grade, cap = s.get("grade"), s.get("position_cap")
        stance = s.get("stance")
        # 档位分界 45/60/75：距最近分界 <2 分时档位会随数据微差翻转，此时按低档执行并标注
        edge = round(min(abs(total - b) for b in (45, 60, 75)), 1) if total is not None else None
        res["score"] = {**s, "_norm": {"earned": raw, "available": avail, "total": total,
                                       "normalized": s.get("total") is None}}
        res["grade"], res["position_cap"], res["stance"] = grade, cap, stance
        res["edge"] = {"nearest_boundary": edge,
                       "unstable": bool(edge is not None and edge < 2),
                       "boundaries": [45, 60, 75]}
        res["weights"] = s.get("effective_weights") or {}
    except Exception as e:                                     # noqa: BLE001
        res["score_error"] = f"{type(e).__name__}: {e}"

    res["red6"] = _red6(args.date, root)
    path = os.path.join(args.out_dir, f"risk_{args.date}.json")
    os.makedirs(args.out_dir, exist_ok=True)
    json.dump(res, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=str)
    print(f"[risk] {path} grade={res.get('grade')} cap={res.get('position_cap')}")
    return path


def _red6(D: str, root: str) -> List[dict]:
    """原报告表 12-5 六条红线逐条判定（点位/资金阈值型）"""
    pro = get_pro(root)
    prev = _prev_trade_date(pro, D)
    prev2 = _prev_trade_date(pro, prev)

    def close(code, d):
        h = pro.index_daily(ts_code=code, start_date=d, end_date=d)
        return float(h.close.iloc[0]) if len(h) else None

    def amt(d):
        dd = pro.daily(trade_date=d)
        return round(float(dd.amount.sum()) / 1e5, 1)

    sh = {prev: close("000001.SH", prev), D: close("000001.SH", D)}
    hs = {prev: close("000300.SH", prev), D: close("000300.SH", D)}
    am = {prev: amt(prev), D: amt(D)}
    m_now, m_prev = pro.margin(trade_date=prev), pro.margin(trade_date=prev2)
    margin_chg = round(float(m_now.rzye.sum() + m_now.rqye.sum()) / 1e8
                       - float(m_prev.rzye.sum() + m_prev.rqye.sum()) / 1e8, 2)
    eco = pro.fund_daily(ts_code="159928.SZ", start_date=(datetime.strptime(D, "%Y%m%d") - timedelta(days=60)).strftime("%Y%m%d"), end_date=D).sort_values("trade_date")
    cons_close = float(eco.close.iloc[-1]) if len(eco) else None
    cons_ma20 = float(eco.close.tail(20).mean()) if len(eco) >= 20 else None

    etf_path = os.path.join("out", f"collect_{D}.json")
    huijin = None
    try:
        huijin = json.load(open(etf_path, encoding="utf-8")).get("etf_net", {}).get("net_yi")
    except Exception:                                          # noqa: BLE001
        pass

    rows = []
    for name, th, kind, code, action in RED6_SPEC:
        if kind == "index":
            ser = sh if code == "000001.SH" else hs
            v = f"{prev} {ser[prev]:,.2f} ／ {D} {ser[D]:,.2f}"
            hit = all(x is not None and x < th for x in (ser[prev], ser[D]))
        elif kind == "amount":
            v = f"{prev} {am[prev]:,.0f} ／ {D} {am[D]:,.0f}"
            hit = all(am[d] < th for d in (prev, D))
        elif kind == "huijin":
            v = f"{prev} 12 只合计 {huijin:+.2f} 亿" if huijin is not None else "未取到"
            hit = huijin is not None and huijin < th
        elif kind == "margin":
            v = f"{prev2} → {prev}（{margin_chg:+.2f} 亿）"
            hit = margin_chg < th
        else:  # cons_etf
            v = f"收盘 {cons_close:.3f} vs MA20 {cons_ma20:.4f}" if cons_close and cons_ma20 else "未取到"
            hit = bool(cons_close and cons_ma20 and cons_close < cons_ma20)
        rows.append({"name": name, "reading": v, "hit": hit, "action": action})
    return rows


# ── render ────────────────────────────────────────────────────
def cmd_render(args) -> str:
    import html_render
    return html_render.build(args.date, args.out_dir)


def main() -> None:
    ap = argparse.ArgumentParser(description="股市收评三段式生成器")
    ap.add_argument("cmd", choices=["collect", "risk", "render", "all"])
    ap.add_argument("--date", required=True, help="交易日 YYYYMMDD")
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--dh-root", default=None, help="datahub-multi-tier 路径")
    args = ap.parse_args()

    if args.cmd in ("collect", "all"):
        cmd_collect(args)
    if args.cmd in ("risk", "all"):
        cmd_risk(args)
    if args.cmd in ("render", "all"):
        cmd_render(args)


if __name__ == "__main__":
    main()