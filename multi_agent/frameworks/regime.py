"""状态官（regime）：把「机制」定义成可统计对象，按机械规则判状态，并给历史效果。

为什么单独一个角色
------------------
事件官只排日期（什么时候可能发生什么），不判「现在是什么状态」。**日期是事实，
状态是推断**；两者混在一个角色里，判错了追不到是哪一层错。所以这里只做判定：
读 `config/regimes.json` 的机制表，按规则判某一段是否 triggered，输出
`rule / value / n / path`，不投票、不改裁决。

三条规矩（与事件研究器同一套口径）
----------------------------------
1. **能机械判才判**：规则只有四种——均线位置、距高点回撤、宽度、事件密度，
   外加一个「外部值」接口。规则里不许出现形容词；表外机制一律 `unknown`。
2. **样本不够不给效果**：历史同类触发 < 5 次 → `effect=None` 并写原因，
   不许拿一次样本冒充规律（与分位「样本 < 5 不给」同一条纪律）。
3. **缺数据写缺什么**：外部机制（信用利差 / capex 兑现 / FCF 缺口 / 电力缺口）
   没有数据源 → `status=unknown`，等 `--regime-data` 注入，绝不猜。

状态取值
--------
    triggered      规则成立（有数据）
    quiet          规则不成立（有数据）
    unknown        外部值缺失，判不了（不是「没发生」）
    insufficient   篮子为空 / 段内数据不够（不猜）
    degraded       全局缺 prices 或 regimes（整块不出数）

只用标准库；价格由调用方注入，本模块不取数、不联网、不调模型。
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REGIMES = ROOT / "config" / "regimes.json"

#: 历史同类触发少于此数不给效果（与 event_study.MIN_PCTILE_SAMPLE 一致）
MIN_EFFECT_SAMPLE = 5

#: 判不了的状态（都要带原因，不许当「没触发」用）
NOT_MEASURED = ("unknown", "insufficient", "degraded")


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


def _normalize(prices: Any) -> Dict[str, List[Tuple[date, float]]]:
    """{symbol: [{date, close}, ...]} → {symbol: [(date, close), ...] 升序}。"""
    out: Dict[str, List[Tuple[date, float]]] = {}
    if not isinstance(prices, dict):
        return out
    for sym, rows in prices.items():
        seq: List[Tuple[date, float]] = []
        for row in rows or []:
            if isinstance(row, dict):
                day, close = _parse_day(row.get("date")), row.get("close")
            else:
                continue
            if day and isinstance(close, (int, float)) and close > 0:
                seq.append((day, float(close)))
        seq.sort(key=lambda x: x[0])
        dedup: List[Tuple[date, float]] = []
        for day, close in seq:
            if dedup and dedup[-1][0] == day:
                dedup[-1] = (day, close)
            else:
                dedup.append((day, close))
        if dedup:
            out[str(sym)] = dedup
    return out


def _close_on_or_before(rows: Sequence[Tuple[date, float]],
                        day: date) -> Optional[float]:
    hit = None
    for d, c in rows:
        if d <= day:
            hit = c
        else:
            break
    return hit


def _basket_ret(series: Dict[str, List[Tuple[date, float]]],
                symbols: Sequence[str], d0: date, d1: date) -> Optional[float]:
    """篮子等权收益：d0 收盘 → d1 收盘。缺任一成分就从样本里剔除并计数。"""
    used: List[float] = []
    for sym in symbols:
        rows = series.get(sym) or []
        a, b = _close_on_or_before(rows, d0), _close_on_or_before(rows, d1)
        if a and b:
            used.append(b / a - 1.0)
    if not used:
        return None
    return sum(used) / len(used)


def _ma(rows: Sequence[Tuple[date, float]], as_of: date, n: int) -> Optional[float]:
    closes = [c for d, c in rows if d <= as_of][-n:]
    if len(closes) < n:
        return None
    return sum(closes) / n


def _segments(as_of: date, back_days: int, kind: str) -> List[Dict[str, Any]]:
    """把回看区间切段：week（自然周，周一起）/ month（自然月）。"""
    lo = as_of - timedelta(days=back_days)
    out: List[Dict[str, Any]] = []
    if kind == "month":
        cur = date(lo.year, lo.month, 1)
        while cur <= as_of:
            nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
            end = min(nxt - timedelta(days=1), as_of)
            out.append({"start": max(cur, lo).isoformat(), "end": end.isoformat()})
            cur = nxt
        return out
    cur = lo - timedelta(days=lo.weekday())
    while cur <= as_of:
        end = min(cur + timedelta(days=6), as_of)
        out.append({"start": max(cur, lo).isoformat(), "end": end.isoformat()})
        cur = cur + timedelta(days=7)
    return out


def _eval_rule(rule: Dict[str, Any], universe: Sequence[str],
               series: Dict[str, List[Tuple[date, float]]],
               day: date,
               events: Sequence[Dict[str, Any]],
               ext: Dict[str, Any]) -> Tuple[Optional[bool], Optional[float], str, int]:
    """返回 (是否触发, 度量值, 依据描述, 样本数)。None 表示判不了（不要当 false）。"""
    kind = str(rule.get("type") or "")
    if kind == "ma_position_below":
        n = int(rule.get("ma") or 60)
        closes = []
        for sym in universe:
            rows = series.get(sym) or []
            close, ma = _close_on_or_before(rows, day), _ma(rows, day, n)
            if close and ma:
                closes.append(close < ma)
        if not closes:
            return None, None, f"MA{n}：无足够价格", 0
        hit = sum(1 for x in closes if x) / len(closes)
        ret20 = _basket_ret(series, universe, day - timedelta(days=28), day)
        extra_ok = True
        if rule.get("extra") == "ret20_below_zero":
            extra_ok = ret20 is not None and ret20 < 0
        return (hit >= 0.5 and extra_ok), hit, f"MA{n} 下方占比 {hit:.0%}；20 日收益 {ret20}", len(closes)
    if kind == "drawdown_from_high":
        look = int(rule.get("lookback") or 120)
        thr = float(rule.get("threshold") or -0.12)
        vals = []
        for sym in universe:
            rows = [c for d, c in (series.get(sym) or []) if d <= day][-look:]
            if len(rows) >= 2:
                vals.append(rows[-1] / max(rows) - 1.0)
        if not vals:
            return None, None, f"回撤{look}：无足够价格", 0
        dd = sum(vals) / len(vals)
        return (dd <= thr), dd, f"{look} 日回撤 {dd:.2%}（阈值 {thr:.0%}）", len(vals)
    if kind == "breadth_below":
        win = int(rule.get("window") or 5)
        thr = float(rule.get("threshold") or 0.34)
        flags = []
        for sym in universe:
            rows = [c for d, c in (series.get(sym) or []) if d <= day]
            if len(rows) > win:
                flags.append(rows[-1] > rows[-1 - win])
        if not flags:
            return None, None, f"宽度{win}：无足够价格", 0
        share = sum(1 for x in flags if x) / len(flags)
        return (share < thr), share, f"近 {win} 日上涨占比 {share:.0%}（阈值 {thr:.0%}）", len(flags)
    if kind == "event_density":
        words = [str(w) for w in (rule.get("keywords") or [])]
        need = int(rule.get("min_count") or 2)
        hits = 0
        for item in events:
            day_i = _parse_day(item.get("date"))
            if not day_i or abs((day_i - day).days) > 3:
                continue
            text = str(item.get("event") or "") + str(item.get("source") or "")
            if any(w in text for w in words):
                hits += 1
        return (hits >= need), float(hits), f"近 7 日命中事件 {hits} 条（阈值 {need}）", hits
    if kind == "external_value":
        key = str(rule.get("key") or "")
        if key not in ext:
            return None, None, f"外部值 {key} 未注入", 0
        val = ext[key]
        if not isinstance(val, (int, float)):
            return None, None, f"外部值 {key} 非数值：{val!r}", 0
        thr = float(rule.get("threshold") or 0.0)
        op = str(rule.get("op") or "gt")
        hit = float(val) > thr if op == "gt" else float(val) < thr
        return hit, float(val), f"{key}={val}（{op} {thr}）", 1
    return None, None, f"未知规则类型 {kind}（不进结论）", 0


def _effect(series, universe, symbols_bench, rule, day, window,
            history_days: int) -> Optional[Dict[str, Any]]:
    """历史同类触发的效果：trend=篮子绝对收益，detrended=篮子 − 对照组。

    对照组缺失时 detrended 置 None（不补），并说明原因。
    """
    as_of = day
    seen = []
    probe = as_of - timedelta(days=history_days)
    step = 0
    while probe <= as_of:
        hit, _, _, _ = _eval_rule(rule, universe, series, probe, [], {})
        if hit:
            r = _basket_ret(series, universe, probe, probe + timedelta(days=window))
            if r is not None:
                seen.append((probe, r))
        probe += timedelta(days=1)
        step += 1
        if step > history_days:                 # 防死循环
            break
    if len(seen) < MIN_EFFECT_SAMPLE:
        return None
    trends = [r for _, r in seen]
    detrended: Optional[List[float]] = None
    if symbols_bench:
        detrended = []
        for probe, r in seen:
            b = _basket_ret(series, symbols_bench, probe, probe + timedelta(days=window))
            if b is None:
                detrended = None
                break
            detrended.append(r - b)
    return {"trend": round(sum(trends) / len(trends), 6),
            "detrended": (round(sum(detrended) / len(detrended), 6)
                          if detrended else None),
            "n": len(seen),
            "hit_rate": round(sum(1 for r in trends if r > 0) / len(trends), 4),
            "window": window}


def judge(prices: Any, regimes_doc: Any, as_of: Optional[str] = None,
          segment: str = "week", back_days: int = 60,
          events: Optional[Sequence[Dict[str, Any]]] = None,
          regime_data: Optional[Dict[str, Any]] = None,
          benchmark: Optional[Sequence[str]] = None,
          history_days: int = 250,
          errors: Optional[List[str]] = None,
          missing: Optional[List[str]] = None) -> Dict[str, Any]:
    """状态官主入口：机制表 × 价格 × 日历 → 每周每机制的状态与效果。"""
    errors = errors if errors is not None else []
    missing = missing if missing is not None else []
    base: Dict[str, Any] = {"name": "状态官", "path": "rule", "llm": False}

    series = _normalize(prices)
    if not series:
        return {**base, "ok": False, "degraded": True,
                "reason": "没有价格数据：状态官要注入 prices（日线），本角色不取数、不联网"}
    if not isinstance(regimes_doc, dict) or not (regimes_doc.get("regimes") or []):
        return {**base, "ok": False, "degraded": True,
                "reason": "机制表为空：需要 config/regimes.json 的 regimes[]（先定义机制才能判）"}

    day = _parse_day(as_of) or date.today()
    universes = regimes_doc.get("as_of_universe") or {}
    ext = regime_data or {}
    evs = list(events or [])
    segs = _segments(day, back_days, segment)
    rows: List[Dict[str, Any]] = []

    for reg in regimes_doc.get("regimes") or []:
        if not isinstance(reg, dict) or not str(reg.get("id") or "").strip():
            continue
        uid = str(reg.get("universe") or "")
        uni = universes.get(uid) or {}
        symbols = [str(s) for s in (uni.get("symbols") or []) if str(s).strip()]
        rule = reg.get("rule") or {}
        metric = reg.get("metric") or {}
        window = int(metric.get("window") or 20)
        for seg in segs:
            end_day = _parse_day(seg["end"]) or day
            if not symbols:
                status, value, detail, n = "insufficient", None, "篮子成分为空（不猜）", 0
                hit = None
            else:
                hit, value, detail, n = _eval_rule(rule, symbols, series, end_day, evs, ext)
                status = ("triggered" if hit else "quiet") if hit is not None else "unknown"
            effect = None
            if hit:
                effect = _effect(series, symbols, benchmark, rule, end_day,
                                 window, min(history_days, 400))
                if effect is None:
                    missing.append(f"{reg.get('id')} 历史同类触发 < {MIN_EFFECT_SAMPLE}，"
                                   "效果不给（不补数）")
            rows.append({"segment": seg, "regime_id": reg.get("id"),
                         "label": reg.get("label") or reg.get("id"),
                         "kind": reg.get("kind"), "universe": uid,
                         "universe_version": uni.get("version") or "",
                         "status": status,
                         "value": None if value is None else round(float(value), 6),
                         "detail": detail, "n": n,
                         "effect": effect,
                         "path": "rule",
                         "source": reg.get("source") or ""})

    counted = [r for r in rows if r["status"] not in NOT_MEASURED]
    return {**base, "ok": True, "as_of": day.isoformat(),
            "segment_kind": segment, "back_days": back_days,
            "segments": segs, "evaluations": rows,
            "meta": {"regimes": len(regimes_doc.get("regimes") or []),
                     "evaluated": len(rows), "measured": len(counted),
                     "history_days": history_days,
                     "note": "triggered/quiet 才有数；unknown=外部值未注入，"
                             "insufficient=数据不够，都不当「没发生」"},
            "missing": missing, "errors": errors}


def load_json(path: Optional[str]) -> Any:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="状态官：机制表 × 价格 → 每段每机制的状态")
    ap.add_argument("--prices", required=True, help="价格 JSON：{symbol: [{date, close}]}")
    ap.add_argument("--regimes", default=str(DEFAULT_REGIMES), help="机制表 JSON")
    ap.add_argument("--as-of", default=None, help="基准日 YYYY-MM-DD，默认今天")
    ap.add_argument("--segment", default="week", choices=["week", "month"])
    ap.add_argument("--back-days", type=int, default=60)
    ap.add_argument("--history-days", type=int, default=250)
    ap.add_argument("--events", default=None, help="事件日历 JSON（含 events[]）")
    ap.add_argument("--regime-data", default=None, help="外部值 JSON：{key: 数值}")
    ap.add_argument("--benchmark", default=None, help="对照组代码，逗号分隔（去趋势用）")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    errors: List[str] = []
    try:
        prices = load_json(args.prices)
        regimes = load_json(args.regimes)
        events = (load_json(args.events) or {}).get("events") if args.events else []
        ext = load_json(args.regime_data) or {}
    except Exception as exc:                        # noqa: BLE001
        print(f"输入读取失败：{type(exc).__name__}: {exc}")
        return 2
    bench = [s.strip() for s in (args.benchmark or "").split(",") if s.strip()]
    out = judge(prices, regimes, args.as_of, args.segment, args.back_days,
                events, ext, bench or None, args.history_days, errors,
                None)
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"状态 {len(out.get('evaluations') or [])} 条 → {args.out}")
    else:
        print(text)
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())