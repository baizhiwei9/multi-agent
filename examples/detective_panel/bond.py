"""债券交易员：两个决策席（宏观 / 技术）+ 风控闸门。

口径（用户定，别自创）
----------------------
- 技术席**只看 MA40 与 MA160 的交叉**（多/空/观望 + 失效条件），不看别的指标；
- 风控（Risk Manager）两条触发：① MA40 死叉 MA160；② MA160 向下（`slope_days` 内）；
  触发就降仓/清仓，不让经理的结论盖过去；
- 宏观席看美联储路径、中美利差、国内资金面与政策、供需与机构行为；
- 数据用债券 ETF 日线（10Y=511260、30Y=511090）算均线；引用必须带日期与代码。

为什么用 ETF 而不是国债期货：ETF 日线可得、复权稳定、MA 信号干净；期货要处理换月与
基差，均线会被换月跳空污染。真要交易期货，把 symbols 换成期货代码即可，均线口径不变。
"""
from __future__ import annotations

import json
import math
import os
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "bond_panel.json"

DATA_TAG = "债券ETF日线（新浪）"


# ───────────────────────────────────────────── 配置
def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    p = Path(path or os.environ.get("BOND_PANEL_CONFIG") or CONFIG)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ───────────────────────────────────────────── 数据
_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}


def fetch_closes(symbol: str, datalen: int = 400) -> List[Tuple[str, float]]:
    """新浪日线收盘（升序）；拿不到就抛异常，不补数。"""
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           f"?symbol={symbol}&scale=240&ma=no&datalen={int(datalen)}")
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        rows = json.loads(r.read().decode("utf-8", errors="replace"))
    out = [(str(x["day"]), float(x["close"])) for x in rows]
    if len(out) < 170:
        raise ValueError(f"{symbol} 样本不足（{len(out)} 根，<170）")
    return out


def _ma(values: List[float], n: int, offset: int = 0) -> Optional[float]:
    end = len(values) - offset
    if end < n:
        return None
    return sum(values[end - n:end]) / n


def ma_state(rows: List[Tuple[str, float]], fast: int = 40, slow: int = 160,
             slope_days: int = 10) -> Dict[str, Any]:
    """MA40/MA160 状态：价格位置、交叉、MA160 斜率、区间分位。"""
    dates = [d for d, _ in rows]
    closes = [c for _, c in rows]
    ma_f, ma_s = _ma(closes, fast), _ma(closes, slow)
    ma_s_prev = _ma(closes, slow, slope_days)
    ma_f_prev = _ma(closes, fast, slope_days)
    if ma_f is None or ma_s is None:
        raise ValueError("样本不足以算 MA160")
    win = closes[-slow:]
    hi, lo = max(win), min(win)
    pos = (closes[-1] - lo) / (hi - lo) * 100 if hi > lo else None

    cross, cross_date, cross_days = "none", "", None
    for i in range(max(1, len(closes) - 60), len(closes)):
        f_now, s_now = _ma(closes[: i + 1], fast), _ma(closes[: i + 1], slow)
        f_pre, s_pre = _ma(closes[: i], fast), _ma(closes[: i], slow)
        if None in (f_now, s_now, f_pre, s_pre):
            continue
        if f_pre <= s_pre and f_now > s_now:
            cross, cross_date, cross_days = "golden", dates[i], len(closes) - 1 - i
        elif f_pre >= s_pre and f_now < s_now:
            cross, cross_date, cross_days = "death", dates[i], len(closes) - 1 - i

    return {"date": dates[-1], "close": closes[-1], "ma_fast": ma_f, "ma_slow": ma_s,
            "spread_pct": (ma_f / ma_s - 1) * 100,
            "price_vs_fast_pct": (closes[-1] / ma_f - 1) * 100,
            "price_vs_slow_pct": (closes[-1] / ma_s - 1) * 100,
            "ma_fast_up": ma_f > (ma_f_prev or ma_f),
            "ma_slow_up": ma_s > (ma_s_prev or ma_s),
            "cross": cross, "cross_date": cross_date, "cross_days": cross_days,
            "high": hi, "low": lo, "position_pct": pos,
            "ret20_pct": (closes[-1] / closes[-21] - 1) * 100 if len(closes) > 21 else None,
            "ret60_pct": (closes[-1] / closes[-61] - 1) * 100 if len(closes) > 61 else None,
            "bars": len(closes), "fast": fast, "slow": slow}


def risk_gate(state: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """风控闸门：死叉 / MA160 向下 → 降仓或清仓（规则优先，经理不能覆盖）。"""
    cfg = cfg or load_config()
    risk = cfg.get("risk") or {}
    death = state.get("cross") == "death" or state["ma_fast"] < state["ma_slow"]
    slow_down = not state.get("ma_slow_up", True)
    if death and slow_down:
        gate = str(risk.get("both") or "清仓")
        reasons = ["MA40 已死叉 MA160", "MA160 拐头向下"]
    elif death:
        gate = str(risk.get("death_cross") or "清仓")
        reasons = ["MA40 已死叉 MA160"]
    elif slow_down:
        gate = str(risk.get("ma160_down") or "减仓")
        reasons = ["MA160 拐头向下"]
    else:
        gate = "正常"
        reasons = ["MA40 在 MA160 上方，且 MA160 未拐头"]
    return {"gate": gate, "reasons": reasons, "death_cross": death, "ma_slow_down": slow_down}


# ───────────────────────────────────────────── 收益率与利差
def _edb_series(code: str, n: int = 900) -> List[Tuple[str, float]]:
    """DataHub EDB 单序列：用 `get_series`（`get_series_result` 在 2026-11 有
    `truth value of a DataFrame is ambiguous` 的 bug，别走那条）。"""
    from data_hub.core.private_edb import get_series  # 延迟导入：框架不强依赖 DataHub
    df = get_series(code)
    df = df.dropna().sort_values("date")
    rows = [(str(d)[:10], float(v)) for d, v in zip(df["date"], df["value"])]
    if not rows:
        raise ValueError(f"{code} 无数据")
    return rows[-n:]


def _fred_series(series_id: str, n: int = 900) -> List[Tuple[str, float]]:
    """FRED CSV 兜底（官方，不需要 key）：DGS10 / DGS2。"""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        text = r.read().decode("utf-8", errors="replace")
    rows: List[Tuple[str, float]] = []
    for line in text.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            rows.append((parts[0], float(parts[1])))
        except ValueError:
            continue          # FRED 用 "." 表示缺值
    if not rows:
        raise ValueError(f"FRED {series_id} 无数据")
    return rows[-n:]


def _ak_cn_curve(days: int = 420) -> Dict[str, Any]:
    """中债国债曲线兜底（akshare）：取最近一日的 10Y/30Y。"""
    import akshare as ak
    from datetime import date, timedelta
    end = date.today()
    start = end - timedelta(days=days)
    df = ak.bond_china_yield(start_date=start.strftime("%Y%m%d"),
                             end_date=end.strftime("%Y%m%d"))
    sub = df[df["曲线名称"] == "中债国债收益率曲线"].sort_values("日期")
    if sub.empty:
        raise ValueError("中债国债曲线为空")
    row = sub.iloc[-1]
    return {"date": str(row["日期"])[:10], "cn10y": float(row["10年"]),
            "cn30y": float(row["30年"]) if str(row["30年"]) not in ("", "nan") else None}


def _pct(rows: List[Tuple[str, float]], value: float) -> Optional[float]:
    vals = [v for _, v in rows]
    if not vals:
        return None
    return sum(1 for v in vals if v <= value) / len(vals) * 100


def fetch_yields() -> Dict[str, Any]:
    """三条腿取收益率：DataHub（CN10Y/CN30Y/US10Y/US2Y）→ 中债/FRED 兜底。

    每条腿各自记 `date/source`；取不到就进 `missing`，不拿旧值冒充最新。
    """
    out: Dict[str, Any] = {"values": {}, "missing": {}, "percentile": {}}

    def put(key: str, rows: List[Tuple[str, float]], source: str) -> None:
        d, v = rows[-1]
        out["values"][key] = {"value": v, "date": d, "source": source}
        out["percentile"][key] = _pct(rows, v)

    for key, code, fred in (("us10y", "RATE.US.10Y", "DGS10"),
                            ("us2y", "RATE.US.2Y", "DGS2")):
        try:
            put(key, _edb_series(code), f"datahub:{code}")
        except Exception:
            try:
                put(key, _fred_series(fred), f"fred:{fred}")
            except Exception as exc:  # noqa: BLE001
                out["missing"][key] = f"{type(exc).__name__}: {exc}"

    for key, code in (("cn10y", "RATE.CN.10Y"), ("cn30y", "RATE.CN.30Y")):
        try:
            put(key, _edb_series(code), f"datahub:{code}")
        except Exception:
            try:
                cur = _ak_cn_curve()
                val = cur.get(key)
                if val is None:
                    raise ValueError("中债曲线无该期限")
                out["values"][key] = {"value": val, "date": cur["date"],
                                      "source": "akshare:中债国债曲线"}
                out["percentile"][key] = None
            except Exception as exc:  # noqa: BLE001
                out["missing"][key] = f"{type(exc).__name__}: {exc}"

    cn = (out["values"].get("cn10y") or {}).get("value")
    us = (out["values"].get("us10y") or {}).get("value")
    if cn is not None and us is not None:
        out["spread"] = {"value": us - cn,
                         "date": max((out["values"]["cn10y"]["date"],
                                      out["values"]["us10y"]["date"])),
                         "unit": "pct"}
    out["ok"] = bool(out["values"])
    return out


def _yield_block(yields: Optional[Dict[str, Any]]) -> str:
    if not yields or not yields.get("values"):
        return "（收益率数据本轮没取到：只能用价格与均线判断，不许编收益率）"
    lines = []
    for key, label in (("cn10y", "中国 10Y"), ("cn30y", "中国 30Y"),
                       ("us10y", "美国 10Y"), ("us2y", "美国 2Y")):
        item = (yields.get("values") or {}).get(key)
        if not item:
            continue
        pct = (yields.get("percentile") or {}).get(key)
        lines.append(f"- {label}：{item['value']:.4f}%（{item['date']}，{item['source']}）"
                     + (f"，近 3 年分位 {pct:.0f}%" if isinstance(pct, (int, float)) else ""))
    spread = yields.get("spread")
    if spread:
        lines.append(f"- 中美 10Y 利差（美−中）：{spread['value']:+.2f} 个百分点"
                     f"（{spread['date']}）")
    for key, why in (yields.get("missing") or {}).items():
        lines.append(f"- 缺 {key}：{why}")
    return "\n".join(lines)


# ───────────────────────────────────────────── 提示词
BOND_SYSTEM = ("你是债券交易团队的一员，只使用提示词里给出的证据（价格/均线/新闻/日历），"
               "不许自己找数、不许编数字；证据缺什么就写缺什么。结论必须能被证伪。")


def _ma_block(state: Dict[str, Any]) -> str:
    pos = state.get("position_pct")
    return "\n".join([
        f"- 标的：{state.get('symbol') or ''}（{DATA_TAG}），最新 {state['date']} 收 {state['close']:.3f}",
        f"- MA{state['fast']} = {state['ma_fast']:.3f}；MA{state['slow']} = {state['ma_slow']:.3f}；"
        f"差值 {state['spread_pct']:+.2f}%",
        f"- 价格相对 MA{state['fast']} {state['price_vs_fast_pct']:+.2f}%，"
        f"相对 MA{state['slow']} {state['price_vs_slow_pct']:+.2f}%",
        f"- 交叉：{state['cross']}" + (f"（{state['cross_date']}，{state['cross_days']} 个交易日前）"
                                       if state.get("cross_date") else "（近 60 日无交叉）"),
        f"- MA{state['slow']} {'向上' if state.get('ma_slow_up') else '向下'}；"
        f"MA{state['fast']} {'向上' if state.get('ma_fast_up') else '向下'}",
        f"- 160 日区间 {state['low']:.3f}–{state['high']:.3f}，当前位置 "
        + (f"{pos:.0f}%" if pos is not None else "—")
        + f"；20 日 {state['ret20_pct']:+.2f}%，60 日 {state['ret60_pct']:+.2f}%",
    ])


def _news_block(items: List[Dict[str, Any]], limit: int = 8) -> str:
    if not items:
        return "（本轮没有过线的新闻：只用价格与均线判断，不许补新闻）"
    lines = []
    for it in items[:limit]:
        lines.append(f"- [{it.get('importance', '—')}/10] {it.get('title')}"
                     f"（{it.get('source') or '—'}，{it.get('published') or '—'}）："
                     f"{it.get('why') or '—'}")
    return "\n".join(lines)


def technical_prompt(state: Dict[str, Any], news: List[Dict[str, Any]]) -> str:
    return "\n".join([
        "【债券·技术交易员（只看均线）】",
        _ma_block(state),
        "",
        "你的规则（只有这两条，不许加别的指标）：",
        "1) MA40 在 MA160 上方 → 多头排列，做多/持有；MA40 在 MA160 下方 → 空头排列，不做多；",
        "2) 交叉刚发生 → 说明交叉日期与方向；交叉后未破 → 顺势持有。",
        "不看 MACD/RSI/成交量/布林带，也不引用新闻做技术判断（新闻交给宏观席）。",
        "",
        "三行输出：",
        "立场：多 / 空 / 观望（三选一）",
        "依据：（引用上面的均线数值与交叉状态，≤3 条）",
        "失效条件：（哪条均线关系变化就推翻）",
    ])


def macro_prompt(state: Dict[str, Any], news: List[Dict[str, Any]],
                 calendar: List[Dict[str, Any]] | None = None,
                 yields: Optional[Dict[str, Any]] = None) -> str:
    lines = ["【债券·宏观交易员】", _ma_block(state), "",
             "收益率与利差（官方序列）：", _yield_block(yields), "",
             "本轮过线新闻（按交易重要性）：", _news_block(news)]
    if calendar:
        lines += ["", "日历："] + [f"- {c.get('date')} {c.get('event')}" for c in calendar[:6]]
    lines += [
        "",
        "关注：美联储路径（加息/降息、点阵图、实际利率）、中美利差与汇率约束、"
        "国内资金面（DR007/MLF/OMO）、政策（降准降息/LPR）、供给与机构行为。",
        "把每条新闻落到一个变量上：政策利率 / 资金面 / 通胀 / 供需 / 风险偏好；写不出变量的不算依据。",
        "",
        "三行输出：",
        "立场：多 / 空 / 观望（对债券价格，不是对收益率）",
        "依据：（≤3 条，每条写明新闻或数据字段）",
        "失效条件：（1–3 个可观测条件）",
    ]
    return "\n".join(lines)


def manager_prompt(state: Dict[str, Any], views: List[Dict[str, Any]],
                   news: List[Dict[str, Any]]) -> str:
    lines = ["【经理：把两席观点合成一个可执行结论】", _ma_block(state), "", "两席观点："]
    for v in views:
        lines.append(f"- {v.get('speaker')}：{str(v.get('text') or '').replace(chr(10), ' ')[:400]}")
    lines += ["", "新闻（仅作背景，不许替代两席依据）：", _news_block(news), "",
              "四行输出：",
              "方向：多 / 空 / 观望",
              "仓位：几成（0–10 成，说明是一次性还是分批）",
              "依据：（哪一席的哪条站得住）",
              "失效条件：（触发就减/清）"]
    return "\n".join(lines)


def risk_prompt(state: Dict[str, Any], gate: Dict[str, Any],
                manager_text: str) -> str:
    return "\n".join([
        "【风控（Risk Manager）：规则优先，经理结论不能覆盖】",
        _ma_block(state),
        "",
        f"规则判定：{gate['gate']}（{'；'.join(gate['reasons'])}）",
        f"经理结论：{str(manager_text or '（空）').replace(chr(10), ' ')[:800]}",
        "",
        "四行输出：",
        f"风控结论：{gate['gate']}（如需调整，必须说明是哪条规则变了）",
        "触发依据：（引用均线数值/交叉状态；知识块里若给了技能实测的利差分位与 DR007，"
        "必须带具体数字，没给就写“未实测”，不许自己编）",
        "对经理结论的处理：放行 / 降一档 / 否决（三选一）",
        "下一次复核点：（例如 MA40 与 MA160 差值转负、或 MA160 斜率转负）",
    ])