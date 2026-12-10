# -*- coding: utf-8 -*-
"""把 collect_*.json + risk_*.json 渲染成一份 12 章收评 HTML。

职责边界：本文件只做排版、编号与文案模板，**不产生任何新数字**。
所有数值都来自两段 JSON；缺项统一渲染为「未取到」，绝不填 0、不估算。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

CSS = """
*{box-sizing:border-box}body{margin:0;padding:32px 20px;background:#f4f5f7;
font:15px/1.75 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#1c2230}
.page{max-width:1080px;margin:0 auto;background:#fff;padding:44px 52px 56px;
box-shadow:0 1px 4px rgba(0,0,0,.08)}
h1{font-size:27px;margin:0 0 6px;letter-spacing:.5px}
.sub{color:#6b7480;font-size:13px;margin-bottom:26px;border-bottom:2px solid #1c2230;padding-bottom:14px}
h2{font-size:19px;margin:38px 0 12px;padding-left:10px;border-left:4px solid #1c2230}
h3{font-size:15px;margin:20px 0 8px;color:#2c3542}
table{width:100%;border-collapse:collapse;margin:10px 0 14px;font-size:13.5px}
th{background:#eceef1;text-align:left;padding:7px 9px;font-weight:600;border-bottom:2px solid #cfd4da}
td{padding:6px 9px;border-bottom:1px solid #e6e9ec}
tr:hover td{background:#fafbfc}
.num{text-align:right;font-variant-numeric:tabular-nums}
.up{color:#c0392b}.down{color:#1e8449}.flat{color:#7b838d}
.card{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:16px 0 8px}
.kpi{background:#f7f8fa;border:1px solid #e3e6ea;border-radius:6px;padding:12px 14px}
.kpi .k{font-size:12px;color:#6b7480}.kpi .v{font-size:21px;font-weight:700;margin-top:2px}
.tag{display:inline-block;padding:1px 7px;border-radius:3px;font-size:12px;margin-right:6px}
.t-hit{background:#fdecea;color:#c0392b;border:1px solid #f5b7b1}
.t-ok{background:#eafaf1;color:#1e8449;border:1px solid #a9dfbf}
.note{background:#fffbea;border-left:3px solid #e6b800;padding:9px 13px;font-size:13px;margin:10px 0}
.miss{color:#8a929c;font-style:normal}
ul{padding-left:20px}li{margin:3px 0}
.foot{margin-top:36px;padding-top:12px;border-top:1px solid #dfe3e7;font-size:12px;color:#7b838d}
@media print{body{background:#fff;padding:0}.page{box-shadow:none}}
"""


def _load(p: str) -> Dict[str, Any]:
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _cls(v: Optional[float]) -> str:
    if v is None:
        return "flat"
    return "up" if v > 0 else ("down" if v < 0 else "flat")


def _n(v, fmt: str = "{:.2f}", miss: str = "未取到") -> str:
    if v is None or v == "":
        return f'<span class="miss">{miss}</span>'
    try:
        return fmt.format(float(v))
    except (TypeError, ValueError):
        return str(v)


def _pct(v) -> str:
    if v is None:
        return '<span class="miss">未取到</span>'
    s = f"{float(v):+.2f}%"
    return f'<span class="{_cls(float(v))}">{s}</span>'


def _tbl(head: List[str], rows: List[List[str]], right: Optional[List[int]] = None) -> str:
    right = right or []
    th = "".join(f'<th class="{"num" if i in right else ""}">{h}</th>' for i, h in enumerate(head))
    body = "".join("<tr>" + "".join(
        f'<td class="{"num" if i in right else ""}">{c}</td>' for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"


def build(date: str, out_dir: str) -> str:
    c = _load(os.path.join(out_dir, f"collect_{date}.json"))
    try:
        r = _load(os.path.join(out_dir, f"risk_{date}.json"))
    except FileNotFoundError:
        r = {"date": date, "score_error": "risk 段未运行"}

    d = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    mk = c.get("market") or {}
    idx = c.get("index") or {}
    lim = c.get("limit") or {}
    mg = c.get("margin") or {}
    etf = c.get("etf_net") or {}
    val = c.get("valuation") or {}
    ind = c.get("industry") or {}
    con = c.get("concept") or {}
    vw = c.get("views") or {}
    sc = r.get("score") or {}
    norm = (sc.get("_norm") or {})
    grade, cap = r.get("grade"), r.get("position_cap")
    red6 = r.get("red6") or []
    n_hit6 = sum(1 for x in red6 if x.get("hit"))

    P: List[str] = []
    P.append(f'<h1>今日股市收评 · {d}</h1>')
    P.append(f'<div class="sub">数据截至 {d} 收盘｜上证 {_n(idx.get("上证指数", {}).get("close"))}'
             f'（{_pct(idx.get("上证指数", {}).get("pct"))}）｜'
             f'风险评分 {_n(norm.get("total"))} · {grade or "未评分"} · 仓位上限 '
             f'{_n(cap, "{:.0f}", "—")}%</div>')

    # 01 一页纸
    P.append("<h2>01 一页纸摘要</h2>")
    up, down, flat = mk.get("up"), mk.get("down"), mk.get("flat")
    breadth = round(up / (up + down + flat) * 100, 1) if up is not None and (up + down + flat) else None
    P.append('<div class="card">')
    P.append(f'<div class="kpi"><div class="k">上证指数</div><div class="v">{_n(idx.get("上证指数", {}).get("close"))}</div>'
             f'<div class="k">{_pct(idx.get("上证指数", {}).get("pct"))}</div></div>')
    P.append(f'<div class="kpi"><div class="k">涨跌家数</div><div class="v">{_n(up, "{:.0f}")}/{_n(down, "{:.0f}")}</div>'
             f'<div class="k">上涨占比 {_n(breadth, "{:.1f}")}%</div></div>')
    P.append(f'<div class="kpi"><div class="k">两市成交</div><div class="v">{_n(mk.get("amount_yi"), "{:,.0f}")} 亿</div>'
             f'<div class="k">涨停 {_n(lim.get("up_limit"), "{:.0f}")} ／ 跌停 {_n(lim.get("down_limit"), "{:.0f}")}</div></div>')
    P.append(f'<div class="kpi"><div class="k">风险评分 · 仓位上限</div><div class="v">{_n(norm.get("total"))}</div>'
             f'<div class="k">{grade or "未评分"} · ≤{_n(cap, "{:.0f}", "—")}%</div></div>')
    P.append("</div>")
    P.append(f'<div class="note">原报告六条红线本期触发 <b>{n_hit6}/6</b>；'
             f'data_hub 三条风控红线本期触发 '
             f'<b>{sum(1 for x in (sc.get("red_flags") or []) if x.get("hit"))}/3</b>。'
             f'两套口径并列、不合并：前者管「要不要减仓」，后者管「能不能上仓位」。</div>')
    edge = r.get("edge") or {}
    if edge.get("unstable"):
        P.append(f'<div class="note">评分 {_n(norm.get("total"))} 距档位分界 '
                 f'{_n(edge.get("nearest_boundary"), "{:.1f}")} 分，档位易随数据微差翻转 —— '
                 f'本期按<b>低档</b>执行：{grade or "—"}／仓位 ≤{_n(cap, "{:.0f}", "—")}%。</div>')

    # 02 指数全景
    P.append("<h2>02 指数全景与量能分位</h2>")
    P.append("<h3>表 2-1 七大指数收盘、涨跌与 250 日量能分位</h3>")
    rows = []
    for name, v in idx.items():
        rows.append([name, _n(v.get("close")), _pct(v.get("pct")),
                     _n(v.get("amount_yi"), "{:,.0f}"),
                     _n(v.get("amt_pct_250"), "{:.0f}") + "%",
                     _n(v.get("amt_median_250"), "{:,.0f}")])
    P.append(_tbl(["指数", "收盘", "涨跌", "成交(亿)", "量能分位", "250日中位(亿)"], rows, [1, 3, 4, 5]))
    P.append('<div class="note">量能分位＝当日成交额在近 250 个交易日中的分位（分位按滚动 5 年口径计算）。'
             '分位 &lt;30% 为缩量、&gt;70% 为放量。</div>')

    # 03 情绪
    P.append("<h2>03 市场情绪：涨跌家数与涨跌停</h2>")
    P.append(_tbl(["指标", "读数", "口径"], [
        ["上涨家数", _n(up, "{:.0f}"), "全 A 逐股 pct_chg &gt; 0"],
        ["下跌家数", _n(down, "{:.0f}"), "全 A 逐股 pct_chg &lt; 0"],
        ["平盘家数", _n(flat, "{:.0f}"), "pct_chg = 0"],
        ["个股涨跌幅中位数", _pct(mk.get("median_pct")), "全 A 中位数（比指数更能反映赚钱效应）"],
        ["涨停家数", _n(lim.get("up_limit"), "{:.0f}"), "收盘价 ≥ 涨停价（stk_limit 自算）"],
        ["跌停家数", _n(lim.get("down_limit"), "{:.0f}"), "收盘价 ≤ 跌停价（stk_limit 自算）"],
    ], [1]))

    # 04 两融
    P.append("<h2>04 杠杆资金：两融余额</h2>")
    P.append(f"<h3>表 4-1 两融余额（{_n(mg.get('as_of'))} 口径，T+1 披露）</h3>")
    P.append(_tbl(["项目", "读数"], [
        ["融资融券余额", _n(mg.get("total_yi"), "{:,.2f}") + " 亿"],
        ["较前一交易日", _pct((mg.get("chg_yi") or 0) / mg["total_yi"] * 100) if mg.get("chg_yi") and mg.get("total_yi") else "未取到"],
        ["变动金额", _n(mg.get("chg_yi"), "{:+,.2f}") + " 亿"],
        ["覆盖标的数", _n(mg.get("rows"), "{:.0f}")],
    ], [1]))
    if mg.get("error"):
        P.append(f'<div class="note">两融取数异常：{mg["error"]}</div>')

    # 05 ETF 资金
    P.append("<h2>05 被动资金：汇金口径 12 只 ETF 净申购</h2>")
    if etf.get("detail"):
        er = [[x["code"], _n(x.get("dshare_wan"), "{:+,.0f}"), _n(x.get("amt_yi"), "{:+.3f}")]
              for x in etf["detail"]]
        er.append(["<b>合计</b>", "—", f'<b>{_n(etf.get("net_yi"), "{:+.2f}")} 亿</b>'])
        P.append("<h3>表 5-1 份额变动 × 收盘价 → 净申购金额</h3>")
        P.append(_tbl(["代码", "份额变动(万份)", "净申购(亿元)"], er, [1, 2]))
        P.append('<div class="note">净申购＝份额差 × 当日收盘价；份额与净值披露有 T+1 时滞，'
                 '本期口径为最近两个已披露交易日。</div>')
    else:
        P.append(f'<div class="note">ETF 份额未取到：{etf.get("error", "无数据")}</div>')

    # 06 估值
    P.append("<h2>06 估值：主要宽基 PE / PB</h2>")
    P.append("<h3>表 6-1 指数估值快照</h3>")
    vr = [[k, _n(v.get("pe")), _n(v.get("pb"), "{:.3f}")] for k, v in val.items() if isinstance(v, dict)]
    P.append(_tbl(["指数", "PE(TTM)", "PB"], vr, [1, 2]) if vr else f'<div class="note">估值未取到：{val.get("error", "无数据")}</div>')

    # 07 行业
    P.append("<h2>07 行业表现（申万一级）</h2>")
    if ind.get("top"):
        rows = [[i + 1, n, _pct(p)] for i, (n, p) in enumerate(ind["top"])]
        P.append(f"<h3>表 7-1 涨幅前十（共 {_n(ind.get('rows'), '{:.0f}')} 个一级行业）</h3>")
        P.append(_tbl(["#", "行业", "涨跌幅"], rows, [2]))
        rows = [[i + 1, n, _pct(p)] for i, (n, p) in enumerate(ind["bottom"])]
        P.append("<h3>表 7-2 跌幅前十</h3>")
        P.append(_tbl(["#", "行业", "涨跌幅"], rows, [2]))
        P.append(f'<div class="note">口径：{ind.get("source")}。跨源（申万 31 ≠ Wind 38）只讲方向、不取均值。</div>')
    else:
        P.append(f'<div class="note">行业未取到：{ind.get("error", "无数据")}</div>')

    # 08 概念
    P.append("<h2>08 概念板块（同花顺 885/886）</h2>")
    if con.get("top"):
        n_neg = con.get("n_neg")
        P.append(f"<h3>表 8-1 涨幅前十（共 {_n(con.get('rows'), '{:.0f}')} 个概念，"
                 f"{'无一为负' if n_neg == 0 else f'仅 {n_neg} 个下跌'}）</h3>")
        P.append(_tbl(["#", "概念", "涨跌幅"], [[i + 1, n, _pct(p)] for i, (n, p) in enumerate(con["top"])], [2]))
        P.append("<h3>表 8-2 涨幅靠后十</h3>")
        P.append(_tbl(["#", "概念", "涨跌幅"], [[i + 1, n, _pct(p)] for i, (n, p) in enumerate(con["bottom"])], [2]))
        P.append('<div class="note">口径：同花顺 885/886 段，接口 pct 与自算 close/pre_close 交叉校验（偏差 &gt;0.01 回退接口值）。'
                 '勿用 875 旧码或新浪概念补负值——同名概念方向相反。</div>')
    else:
        P.append(f'<div class="note">概念未取到：{con.get("error", "无数据")}</div>')

    # 09 机构观点
    P.append("<h2>09 机构观点</h2>")
    if vw.get("strategy"):
        P.append("<h3>表 9-1 策略研报（头部机构近 10 日）</h3>")
        P.append(_tbl(["机构", "日期", "标题"],
                      [[x["org"], x["date"], x["title"]] for x in vw["strategy"]]))
    if vw.get("reports"):
        P.append("<h3>表 9-2 个股研报</h3>")
        P.append(_tbl(["机构", "标的", "评级", "目标价", "标题"],
                      [[x["org"], x["stock"], x["rating"], _n(x.get("tp")), x["title"]] for x in vw["reports"]], [3]))
    if not vw.get("strategy") and not vw.get("reports"):
        P.append('<div class="note">本期未取到机构研报（东财 reportapi 空返回或限流）。空缺处不编造观点。</div>')

    # 10 相位与风险预算
    P.append("<h2>10 市场相位与风险预算</h2>")
    if sc and not r.get("score_error"):
        rows = []
        for k, v in (sc.get("factors") or {}).items():
            rows.append([v.get("name") or k, v.get("layer") or "—",
                         _n(v.get("score"), "{:.2f}"), _n(v.get("weight"), "{:.0f}"),
                         "缺失" if v.get("missing") else "可用"])
        P.append("<h3>表 10-1 14 因子三层打分（情绪 32 ／ 估值 28 ／ 广度 40）</h3>")
        P.append(_tbl(["因子", "层", "得分", "权重", "状态"], rows, [2, 3]))
        P.append(_tbl(["项目", "读数"], [
            ["加权得分（已评部分）", _n(norm.get("earned"), "{:.2f}")],
            ["可评权重合计", _n(norm.get("available"), "{:.0f}")],
            ["归一总分", _n(norm.get("total")) + ("（库层缺失项按可评权重归一）" if norm.get("normalized") else "")],
            ["风险档位", grade or "—"],
            ["仓位上限", _n(cap, "{:.0f}", "—") + "%"],
            ["操作基调", r.get("stance") or "—"],
            ["档位边界", (f'{_n((r.get("edge") or {}).get("nearest_boundary"), "{:.1f}")} 分'
                          f'（{"不稳，按低档" if (r.get("edge") or {}).get("unstable") else "稳定"}）'
                          if r.get("edge") else "—")],
        ], [1]))
    else:
        P.append(f'<div class="note">风险引擎未返回：{r.get("score_error") or "risk 段未运行"}。'
                 '此时不得自行给档位与仓位——缺失即缺失。</div>')

    # 11 红线
    P.append("<h2>11 红线与仓位纪律</h2>")
    P.append("<h3>表 11-1 六条红线（原报告表 12-5 口径：点位/资金阈值型，管「要不要减仓」）</h3>")
    rr = [[x["name"], x.get("reading") or "未取到",
           f'<span class="tag {"t-hit" if x.get("hit") else "t-ok"}">{"触发" if x.get("hit") else "未触发"}</span>',
           x.get("action") or "—"] for x in red6]
    P.append(_tbl(["红线", "本期读数", "判定", "触发后动作"], rr))
    P.append(f'<div class="note">本期触发 {n_hit6}/6。'
             f'{"按纪律减仓，具体见动作列。" if n_hit6 else "六条均未触发，仓位纪律保持。"}</div>')
    P.append("<h3>表 11-2 data_hub 三条风控红线（估值/广度型，管「能不能上仓位」）</h3>")
    rf = sc.get("red_flags") or []
    if rf:
        P.append(_tbl(["红线", "读数", "判定"],
                      [[x.get("name") or x.get("code") or "—", x.get("reading") or "—",
                        f'<span class="tag {"t-hit" if x.get("hit") else "t-ok"}">{"触发" if x.get("hit") else "未触发"}</span>']
                       for x in rf]))
    else:
        P.append('<div class="note">库层红线未返回。</div>')
    P.append("<h3>明日执行清单</h3>")
    bullets = []
    for x in red6:
        if x.get("hit"):
            bullets.append(f'<li><b>{x["name"]}</b> 已触发 → {x.get("action")}</li>')
    bullets.append(f'<li>总仓位上限 <b>{_n(cap, "{:.0f}", "—")}%</b>（{grade or "未评分"}档）</li>')
    bullets.append("<li>成交缩量至量能分位 &lt;30% 时，不加仓、不抄底</li>")
    P.append("<ul>" + "".join(bullets) + "</ul>")

    # 附录
    P.append("<h2>附录 A 口径与数据源</h2>")
    P.append(_tbl(["项", "口径 / 来源"], [
        ["行情与指数", "tushare 代理通道（ttx.dailyfetch.top），daily / index_daily / index_dailybasic"],
        ["涨跌停", "stk_limit 涨停价与收盘价比对自算（不用 limit_list_d，常缺当日）"],
        ["两融", "tushare margin，T+1 披露，融资余额 + 融券余额"],
        ["ETF 资金", "fund_share 份额差 × fund_daily 收盘，12 只宽基名单见脚本 ETF_POOL"],
        ["行业", ind.get("source") or "申万一级"],
        ["概念", con.get("source") or "同花顺 885/886"],
        ["机构观点", "东财 reportapi（/report/jg 策略 + /report/list 个股）"],
        ["风险评分", "data_hub/risk：14 因子 / 三层权重 32-28-40 / 四档 / 三红线一票否决"],
        ["缺失项", "统一渲染为「未取到」，不填 0、不估算；停发指标不进模型"],
    ]))
    P.append('<div class="note">跨源口径（申万 31 ≠ Wind 38 ≠ 同花顺 90+）只讲方向、不取均值、并列标注。'
             '本报告由 stock-review 技能生成，数据经代理通道取得，观点部分为规则与研报摘录，不构成投资建议。</div>')
    P.append(f'<div class="foot">股市收评 · {d} · stock-review 技能 · 生成于 {__import__("datetime").datetime.now():%Y-%m-%d %H:%M}</div>')

    html = ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            f"<title>今日股市收评 · {d}</title><style>{CSS}</style></head><body>"
            f'<div class="page">{"".join(P)}</div></body></html>')
    out = os.path.join(out_dir, f"收评_{date}.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"[render] {out} ({len(html)} bytes)")
    return out