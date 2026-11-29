#!/usr/bin/env python3
"""AC1-VMD probe：把「AC1 状态 + VMD 方向 + MA40」算成**当前**可执行的判断。

为什么要有这一层
----------------
`ac1_vmd_trend_v19.py` 跑完给的是**回测汇总**（胜率/收益/回撤）+ 4 张图，
那是「历史上这套规则怎么样」，回答不了「今天该不该持有」。而且它把结果打到
stdout 的多段文字里，技能 `exec.cmd` 没法用。

这里只做两件事：复用它的函数算**最后一根 K 线**的状态；把结论归一成统一 JSON。
不改策略、不改参数、不重跑回测。

用法：
    python3 ac1vmd_probe.py --script <ac1_vmd_trend_v19.py> [--symbol 510300]

输出（stdout，JSON）：
    {"ok": true, "seat": "ac1vmd", "as_of": "2026-11-27", "symbol": "510300",
     "stance": "hold" | "flat",
     "picks": [{"code", "name", "rank", "score", "reason", "evidence"}],
     "evidence": {"ac1_20", "regime", "vmd_slope", "vmd_dir", "ma40", ...},
     "meta": {"script", "window"}}

它不是选股器：只对一个标的（默认 510300）给「能持有 / 空仓」。取不到数只回
`{"ok": false, "reason": ...}`，不编造状态。
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

DEFAULT_SCRIPT = os.environ.get("AC1_SCRIPT") or ""
SYMBOL_NAME = {"510300": "沪深300ETF", "510500": "中证500ETF", "588000": "科创50ETF"}


def load_module(path: Path):
    """按文件路径加载 ac1 模块（它是单文件脚本，不是包）。"""
    spec = importlib.util.spec_from_file_location("ac1_vmd_trend", str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"加载不了 {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def compute_state(mod, symbol: str) -> dict:
    """复用技能里的四个函数算最后一根 K 线的状态。

    技能内的函数会 print 进度（`[EM] … rows`、`Vol threshold …`），而 exec 契约要求
    **stdout 只有 JSON**，所以把它们的输出改道到 stderr。
    """
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        df = mod.get_etf_data(symbol=symbol)
        df = mod.engineer_features(df)
        df, vol_threshold = mod.detect_regime_ac1(df)

    window = int(getattr(mod, "VMD_WINDOW", 60))
    vwap = df["vwap_5"].values
    trend = mod.compute_vmd_trend(vwap[-window:])
    slope = mod.compute_slope(trend)

    last = df.iloc[-1]
    close = float(last["close"])
    ma40 = float(last["ma40"])
    ma40_slope = float(last["ma40_slope"])
    ac1 = float(last["ac1_20"])
    regime = str(last["regime"])
    vol = float(last["realized_vol_20"])
    vmd_bull = slope > 0
    above = close > ma40
    slope_up = ma40_slope > 0
    ac1_min = float(getattr(mod, "AC1_GOOD_MIN", 0.05))
    entry = (regime == "good") and vmd_bull and above and slope_up

    as_of = str(last["date"])[:10]
    return {"as_of": as_of, "close": close, "ma40": ma40, "ma40_slope": ma40_slope,
            "ac1_20": ac1, "ac1_min": ac1_min, "regime": regime, "vol_20": vol,
            "vol_threshold": float(vol_threshold), "vmd_slope": float(slope),
            "vmd_dir": "bullish" if vmd_bull else "bearish",
            "above_ma40": above, "ma40_slope_up": slope_up,
            "entry": bool(entry), "window": window,
            "rows": int(len(df))}


def build_reason(st: dict) -> str:
    parts = [f"AC1 {st['ac1_20']:+.3f}（门槛 >{st['ac1_min']:.2f}，判 {st['regime']}）",
             f"VMD {'向上' if st['vmd_dir'] == 'bullish' else '向下'}（斜率 {st['vmd_slope']:+.4f}）",
             f"收盘 {st['close']:.3f} vs MA40 {st['ma40']:.3f}（{'上方' if st['above_ma40'] else '下方'}）",
             f"MA40 斜率 {'上行' if st['ma40_slope_up'] else '未上行'}"]
    if not st["entry"]:
        miss = []
        if st["regime"] != "good":
            miss.append("AC1 状态不是 good")
        if st["vmd_dir"] != "bullish":
            miss.append("VMD 方向不向上")
        if not st["above_ma40"]:
            miss.append("收盘跌破 MA40")
        if not st["ma40_slope_up"]:
            miss.append("MA40 未上行")
        parts.append("→ 空仓（" + "、".join(miss) + "）")
    else:
        parts.append("→ 四条件齐备，可持有")
    return "；".join(parts)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="AC1-VMD 当前状态 → stdout JSON")
    ap.add_argument("--script", default=DEFAULT_SCRIPT,
                    help="ac1_vmd_trend_v19.py 的路径（或设 AC1_SCRIPT）")
    ap.add_argument("--symbol", default="510300", help="ETF 代码，默认 510300")
    args = ap.parse_args(argv)

    if not args.script or not Path(args.script).is_file():
        print(json.dumps({"ok": False, "seat": "ac1vmd",
                          "reason": f"找不到策略脚本：{args.script or '(未给 --script/AC1_SCRIPT)'}"},
                         ensure_ascii=False))
        return 0
    try:
        mod = load_module(Path(args.script))
        st = compute_state(mod, args.symbol)
    except Exception as exc:  # noqa: BLE001 - 取数/依赖缺失都要回可读 JSON
        print(json.dumps({"ok": False, "seat": "ac1vmd",
                          "reason": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 0

    code = f"{args.symbol}.SH" if args.symbol.startswith("5") else args.symbol
    picks = []
    if st["entry"]:
        picks.append({"code": code, "name": SYMBOL_NAME.get(args.symbol, args.symbol),
                      "rank": 1, "score": 1.0, "reason": build_reason(st),
                      "evidence": {k: st[k] for k in
                                   ("ac1_20", "regime", "vmd_slope", "vmd_dir",
                                    "ma40", "above_ma40", "ma40_slope_up", "close")}})
    out = {"ok": True, "seat": "ac1vmd", "as_of": st["as_of"], "symbol": code,
           "stance": "hold" if st["entry"] else "flat",
           "picks": picks,
           "reason": build_reason(st),
           "evidence": {k: st[k] for k in
                        ("ac1_20", "ac1_min", "regime", "vol_20", "vol_threshold",
                         "vmd_slope", "vmd_dir", "close", "ma40", "ma40_slope",
                         "above_ma40", "ma40_slope_up", "entry")},
           "meta": {"script": str(args.script), "window": st["window"],
                    "rows": st["rows"], "backtest": "未重跑（本探针只算当前状态）"}}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())