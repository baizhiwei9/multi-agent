"""形态类比官（analog）：拿当前 K 线形态，回历史里找最像的那几段，再看那时发生了什么事。

为什么不是「机制阈值表」
------------------------
机制表回答「现在触发了哪条规则」，但规则是人先写好的，写不到「一个月后云厂商 capex
指引」这种还不在表里的事。**形态类比反过来走**：不问规则，问历史——「过去长得像现在
的那几段，之后都发生了什么」。事件概率由此变成条件频率 P(事件 | 形态相似)，而不是
P(触发某规则)。

怎么算（全部可复算，不含模型）
------------------------------
1. 取当前窗口（默认 60 个交易日）的**收益率序列**，z-score 标准化 → 形态向量；
   用收益率不用价格：100 元和 500 元的 K 线不能直接比。
2. 历史里逐日滑动同长度窗口，同样标准化，算 Pearson 相关；**排除与当前窗口重叠的
   候选**（否则会拿自己跟自己比）。
3. 相关 ≥ `min_corr`（默认 0.80）的按相关降序取前 `top_k`（默认 8），并做非重叠
   去重（相邻匹配至少隔开 `min_gap` 个交易日）。
4. 每个匹配看两件事：
   - **之后怎么走**：`forward_days`（默认 10）的涨跌幅，可带对照组算超额；
   - **那时发生了什么**：事件日历里落在 (匹配结束日, 结束日+forward] 的事件，按类目归并。
5. 事件概率 = 该类目在匹配里出现的次数 / 匹配数。**匹配数 < 5 只给计数、不给概率**
   （与事件研究器的分位、状态官的效果同一条纪律）。

边界
----
- 不联网、不取数：价格与事件由调用方注入（DataHub / CSV / 事件官）。
- 判不了就写判不了：价格不足 `window + forward` 根 → `insufficient`；`min_corr` 内
  一个匹配都没有 → `no_match`，不给「结论」。
- 输出必带口径：窗口长度、top_k、相关阈值、前向天数、匹配数、去重间隔。

只用标准库；同样的输入跑两遍输出一致。
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 匹配数少于此不给概率，只给计数
MIN_SAMPLE = 5

#: 事件类目规则（先看条目自带 category，没有再按关键词归并）
CATEGORY_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("财报/指引", ("财报", "业绩", "指引", "guidance", "季报", "年报")),
    ("融资/信用", ("融资", "发债", "评级", "信用", "利差", "债")),
    ("监管/听证", ("监管", "听证", "调查", "处罚", "反垄断", "诉讼")),
    ("政策/宏观", ("政策", "降准", "降息", "加息", "财政", "补贴", "关税", "PMI", "CPI")),
    ("产业/订单", ("订单", "产能", "扩产", "出货", "涨价", "降价", "中标")),
)


def _parse_day(value: Any) -> Optional[date]:
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "NaT", "nan", "None", "-"):
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _rows(seq: Any) -> List[Tuple[date, float]]:
    out: List[Tuple[date, float]] = []
    for row in seq or []:
        if not isinstance(row, dict):
            continue
        day, close = _parse_day(row.get("date")), row.get("close")
        if day and isinstance(close, (int, float)) and close > 0:
            out.append((day, float(close)))
    out.sort(key=lambda x: x[0])
    dedup: List[Tuple[date, float]] = []
    for day, close in out:
        if dedup and dedup[-1][0] == day:
            dedup[-1] = (day, close)
        else:
            dedup.append((day, close))
    return dedup


def _rets(closes: Sequence[float]) -> List[float]:
    return [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes))
            if closes[i - 1] > 0]


def _zscore(vals: Sequence[float]) -> Optional[List[float]]:
    n = len(vals)
    if n < 2:
        return None
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    if var <= 0:
        return None
    sd = var ** 0.5
    return [(v - mean) / sd for v in vals]


def _pearson(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """两段已标准化的序列的相关系数；长度不等或退化返回 None。"""
    if len(a) != len(b) or len(a) < 3:
        return None
    za, zb = _zscore(a), _zscore(b)
    if za is None or zb is None:
        return None
    return sum(x * y for x, y in zip(za, zb)) / len(za)


def _category(item: Dict[str, Any]) -> str:
    cat = str(item.get("category") or "").strip()
    if cat:
        return cat
    text = f"{item.get('event') or ''}{item.get('source') or ''}"
    for name, words in CATEGORY_RULES:
        if any(w in text for w in words):
            return name
    return "其他"


def analyze(prices: Any, symbol: str, as_of: Optional[str] = None,
            window: int = 60, top_k: int = 8, min_corr: float = 0.80,
            forward_days: int = 10, min_gap: int = 0,
            lookback_years: float = 2.0,
            events: Optional[Sequence[Dict[str, Any]]] = None,
            benchmark: Optional[Sequence[Tuple[date, float]]] = None,
            errors: Optional[List[str]] = None,
            missing: Optional[List[str]] = None) -> Dict[str, Any]:
    """主入口：当前形态 → 历史相似段 → 之后走势 + 当时发生了什么。

    ``lookback_years``（默认 2）是**历史样本要覆盖多久**：只在这个区间里找相似段。
    一年太短——同一段行情在一年里可能只出现过一次，概率就没意义；且慢变量的一年
    窗口容易把结论翻面。样本覆盖不足时**照算但如实标 ``history_ok=False``**，
    不拿短样本冒充两年。
    """
    errors = errors if errors is not None else []
    missing = missing if missing is not None else []
    base: Dict[str, Any] = {"name": "形态类比官", "path": "algo", "llm": False,
                            "symbol": symbol}
    rows = _rows((prices or {}).get(symbol) if isinstance(prices, dict) else None)
    if not rows:
        return {**base, "ok": False, "status": "insufficient",
                "reason": f"没有 {symbol} 的价格序列（本角色不取数、不联网）"}
    day = _parse_day(as_of) or rows[-1][0]
    rows = [(d, c) for d, c in rows if d <= day]
    n_before = len(rows)
    if lookback_years and lookback_years > 0:
        cutoff = day - timedelta(days=int(365 * lookback_years))
        kept = [(d, c) for d, c in rows if d >= cutoff]
        if kept:
            rows = kept
    span_years = round((rows[-1][0] - rows[0][0]).days / 365.0, 2) if rows else 0.0
    history = {"lookback_years": float(lookback_years or 0),
               "rows_before": n_before, "rows": len(rows),
               "first": rows[0][0].isoformat() if rows else None,
               "last": rows[-1][0].isoformat() if rows else None,
               "years": span_years,
               "history_ok": span_years >= float(lookback_years or 0) - 0.1}
    if not history["history_ok"]:
        missing.append(f"历史只覆盖 {span_years} 年（不足 {lookback_years} 年）："
                       "相似段样本偏短，结论要按「历史不足」标，不能当两年用")
    need = window + forward_days
    if len(rows) < need + 2:
        return {**base, "ok": False, "status": "insufficient", "as_of": day.isoformat(),
                "history": history,
                "reason": f"{symbol} 可匹配区间只有 {len(rows)} 根，做形态匹配至少要 "
                          f"{need + 2} 根（窗口 {window} + 前向 {forward_days} + 1）"}
    closes = [c for _, c in rows]
    cur_l = closes[-window:]
    cur_vec = _rets(cur_l)
    cur_end_idx = len(closes) - 1
    cur_start_idx = cur_end_idx - window + 1

    cands: List[Dict[str, Any]] = []
    for i in range(0, len(closes) - window - forward_days + 1):
        end_idx = i + window - 1
        if end_idx >= cur_start_idx:                 # 与当前窗口重叠 → 跳过
            break
        vec = _rets(closes[i:i + window])
        corr = _pearson(cur_vec, vec)
        if corr is None or corr < min_corr:
            continue
        cands.append({"start_idx": i, "end_idx": end_idx, "corr": corr})
    cands.sort(key=lambda x: (-x["corr"], x["start_idx"]))

    matches: List[Dict[str, Any]] = []
    accepted: List[int] = []
    gap = int(min_gap or 0)
    for cand in cands:
        if len(matches) >= top_k:
            break
        if gap and any(abs(cand["end_idx"] - e) < gap for e in accepted):
            continue
        i, end_idx = cand["start_idx"], cand["end_idx"]
        accepted.append(end_idx)
        fwd_ret = closes[end_idx + forward_days] / closes[end_idx] - 1.0
        end_day = rows[end_idx][0]
        fwd_day = rows[end_idx + forward_days][0]
        fwd_excess = None
        if benchmark:
            b0 = _close_on_or_before(benchmark, end_day)
            b1 = _close_on_or_before(benchmark, fwd_day)
            if b0 and b1:
                fwd_excess = fwd_ret - (b1 / b0 - 1.0)
        hit: List[Dict[str, Any]] = []
        for item in events or []:
            if not isinstance(item, dict):
                continue
            d = _parse_day(item.get("date"))
            if d and end_day < d <= fwd_day:
                hit.append({"date": d.isoformat(), "event": item.get("event"),
                            "category": _category(item)})
        matches.append({"start": rows[i][0].isoformat(), "end": end_day.isoformat(),
                        "end_day_plus": fwd_day.isoformat(),
                        "corr": round(cand["corr"], 4),
                        "fwd_ret": round(fwd_ret, 6),
                        "fwd_excess": None if fwd_excess is None else round(fwd_excess, 6),
                        "events": hit})

    if not matches:
        return {**base, "ok": True, "status": "no_match", "as_of": day.isoformat(),
                "window": window, "top_k": top_k, "min_corr": min_corr,
                "forward_days": forward_days, "matches": [],
                "reason": f"历史里没有相关 ≥ {min_corr:.2f} 的段：形态太特殊，"
                          "此时不给事件概率（不硬凑相似）",
                "missing": missing, "errors": errors}

    # 事件类目统计：计数永远给，概率只在样本够时给
    counts: Dict[str, int] = {}
    for m in matches:
        for cat in {e["category"] for e in m["events"]}:
            counts[cat] = counts.get(cat, 0) + 1
    n = len(matches)
    stats = [{"category": cat, "count": c,
              "prob": (round(c / n, 4) if n >= MIN_SAMPLE else None)}
             for cat, c in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    rets = [m["fwd_ret"] for m in matches]
    med = sorted(rets)[n // 2] if n % 2 else (sorted(rets)[n // 2 - 1] + sorted(rets)[n // 2]) / 2
    forward = {"n": n, "median": round(med, 6),
               "mean": round(sum(rets) / n, 6),
               "win_rate": (round(sum(1 for r in rets if r > 0) / n, 4)
                            if n >= MIN_SAMPLE else None)}
    if n < MIN_SAMPLE:
        missing.append(f"匹配只有 {n} 段（< {MIN_SAMPLE}）：收益胜率与事件概率都不给，"
                       "只给计数与各段明细")
    return {**base, "ok": True, "status": "ok", "as_of": day.isoformat(),
            "window": window, "top_k": top_k, "min_corr": min_corr,
            "forward_days": forward_days, "min_gap": gap,
            "lookback_years": float(lookback_years or 0), "history": history,
            "matches": matches,
            "event_stats": stats,
            "no_event_matches": n - len([m for m in matches if m["events"]]),
            "forward": forward,
            "meta": {"note": "形态=窗口内收益率 z-score；相似=Pearson 相关；"
                             "事件窗=(匹配结束日, +forward_days]；"
                             "概率=类目命中匹配数/匹配数，n<5 不给；"
                             "相似段只在最近 lookback_years 年里找"},
            "missing": missing, "errors": errors}


def _close_on_or_before(rows: Sequence[Tuple[date, float]],
                        day: date) -> Optional[float]:
    hit = None
    for d, c in rows:
        if d <= day:
            hit = c
        else:
            break
    return hit


def load_json(path: Optional[str]) -> Any:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="形态类比官：当前 K 线形态 → 历史相似段 → 之后走势与当时发生的事")
    ap.add_argument("--prices", required=True, help="价格 JSON：{symbol: [{date, close}]}")
    ap.add_argument("--symbol", required=True)
    ap.add_argument("--as-of", default=None)
    ap.add_argument("--window", type=int, default=60)
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--min-corr", type=float, default=0.80)
    ap.add_argument("--forward-days", type=int, default=10)
    ap.add_argument("--min-gap", type=int, default=0)
    ap.add_argument("--lookback-years", type=float, default=2.0,
                    help="历史样本覆盖几年（默认 2）；相似段只在这个区间里找")
    ap.add_argument("--events", default=None, help="事件日历 JSON（含 events[]）")
    ap.add_argument("--benchmark", default=None,
                    help="对照组价格 JSON（同 --prices 结构）+ --benchmark-symbol")
    ap.add_argument("--benchmark-symbol", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    errors: List[str] = []
    try:
        prices = load_json(args.prices)
        events = (load_json(args.events) or {}).get("events") if args.events else []
        bench = None
        if args.benchmark and args.benchmark_symbol:
            bp = load_json(args.benchmark)
            bench = _rows((bp or {}).get(args.benchmark_symbol))
    except Exception as exc:                        # noqa: BLE001
        print(f"输入读取失败：{type(exc).__name__}: {exc}")
        return 2
    out = analyze(prices, args.symbol, args.as_of,
                  window=args.window, top_k=args.top_k, min_corr=args.min_corr,
                  forward_days=args.forward_days, min_gap=args.min_gap,
                  lookback_years=args.lookback_years,
                  events=events, benchmark=bench, errors=errors)
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"{out.get('status')}：{len(out.get('matches') or [])} 段 → {args.out}")
    else:
        print(text)
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())