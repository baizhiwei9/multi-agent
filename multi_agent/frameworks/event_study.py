"""事件研究器：事件日锚定多窗口 + 分篮子超额 + 历史分位 + 可选残差分解。

为什么放进通用框架
------------------
「事件发生后，离事件越近的东西跌得越多吗？」这个问题在股票、商品、汇率、
产业链上都一样。差别只在篮子怎么定义、窗口取多长。所以这里只做**算法**：

    · 价格**由调用方注入**（DataHub / CSV / 命令都行），本模块不取数、不联网；
    · 窗口按**交易日偏移**算（事件日 = 0），不是日历日；
    · 每条结论都带样本数与缺失说明，样本不足就明说，不硬给分位。

它补的是 Debate 里最缺的一块证据：报告里「11 月镜像：英伟达 -13.2% / 依赖型
-8.1% / 其余 -5.9% / 竞争者 -3.6%」这类分篮子超额，靠辩论吵不出来，必须算。

口径（写死在代码里，避免每次换算法）
----------------------------------
    base   = 事件日前一交易日收盘（``base="event"`` 时改用事件日收盘）
    ret    = close[事件日 + end] / close[base] - 1
    excess = 篮子收益 - 基准收益（基准默认：所有篮子成分等权）
    pctile = 历史同类事件里 ≤ 当前值的比例（样本 < 5 时不给）

用法
----
    from multi_agent.frameworks.event_study import EventStudy

    es = EventStudy(prices, benchmark="SPY", history_events=["2026-10-15", ...])
    out = es.run("2026-11-11", {"英伟达": ["NVDA"], "直接竞争者": ["AMD", "AVGO"]})
    out["baskets"][0]["excess"]["t1_t3"]

命令行（价格与篮子都给 JSON 文件）：

    python -m multi_agent.frameworks.event_study --prices prices.json \
        --event 2026-11-11 --baskets baskets.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: 默认窗口（交易日偏移，事件日 = 0）：事件当天、事件后 1—3 日、3—20 日
DEFAULT_WINDOWS: Tuple[Dict[str, Any], ...] = (
    {"id": "t0", "start": 0, "end": 0},
    {"id": "t1_t3", "start": 1, "end": 3},
    {"id": "t3_t20", "start": 3, "end": 20},
)

#: 历史样本少于这个数就不给分位（给了也是噪音）
MIN_PCTILE_SAMPLE = 5


def parse_day(value: Any) -> date:
    """认 date / datetime / 'YYYY-MM-DD' / 'YYYYMMDD'；认不出就抛。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    raise ValueError(f"日期认不出：{value!r}")


def _normalize_prices(prices: Mapping[str, Any]) -> Dict[str, List[Tuple[str, float]]]:
    """把多种价格写法统一成 ``{symbol: [(YYYY-MM-DD, close), ...] 升序}``。

    支持三种输入：
        {sym: [(date, close), ...]}
        {sym: {"dates": [...], "close": [...]}}
        {sym: [{"date": ..., "close": ...}, ...]}
    """
    out: Dict[str, List[Tuple[str, float]]] = {}
    for symbol, series in (prices or {}).items():
        rows: List[Tuple[str, float]] = []
        if isinstance(series, Mapping) and "dates" in series:
            for day, close in zip(series.get("dates") or [], series.get("close") or []):
                rows.append((parse_day(day).isoformat(), float(close)))
        else:
            for item in series or []:
                if isinstance(item, Mapping):
                    day, close = item.get("date"), item.get("close")
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    day, close = item[0], item[1]
                else:
                    continue
                try:
                    rows.append((parse_day(day).isoformat(), float(close)))
                except (TypeError, ValueError):
                    continue
        rows.sort(key=lambda x: x[0])
        if rows:
            out[str(symbol)] = rows
    return out


def _index_on_or_before(rows: Sequence[Tuple[str, float]], day: date) -> Optional[int]:
    """返回 ``rows`` 中日期 ≤ day 的最后一个下标；没有返回 None。"""
    target = day.isoformat()
    found: Optional[int] = None
    for i, (d, _) in enumerate(rows):
        if d <= target:
            found = i
        else:
            break
    return found


def _window_return(rows: Sequence[Tuple[str, float]], event_idx: int,
                   end_offset: int, base: str = "prev") -> Optional[float]:
    """按交易日偏移算窗口收益；越界就截到最后一日，返回 None 表示不可算。"""
    if not rows:
        return None
    base_idx = event_idx if base == "event" else event_idx - 1
    if base_idx < 0 or base_idx >= len(rows):
        return None
    end_idx = min(event_idx + int(end_offset), len(rows) - 1)
    if end_idx < base_idx:
        return None
    p0, p1 = rows[base_idx][1], rows[end_idx][1]
    if p0 == 0:
        return None
    return p1 / p0 - 1.0


def _ols(y: Sequence[float], xs: Sequence[Sequence[float]]) -> Dict[str, Any]:
    """最小二乘（纯 Python 高斯消元，不依赖 numpy）：y = a + Σ b·x + e。"""
    n = len(y)
    k = len(xs[0]) + 1 if xs else 1
    if n < k + 1:
        return {"ok": False, "reason": f"样本不足（n={n}, 参数={k}）"}
    # 设计矩阵：[1, x1, x2, ...]
    X = [[1.0] + [float(row[j]) for j in range(len(row))] for row in xs]
    # 正规方程 X'X β = X'y
    XtX = [[sum(X[i][a] * X[i][b] for i in range(n)) for b in range(k)] for a in range(k)]
    Xty = [sum(X[i][a] * float(y[i]) for i in range(n)) for a in range(k)]
    # 高斯消元（带部分主元）
    mat = [XtX[i][:] + [Xty[i]] for i in range(k)]
    for col in range(k):
        pivot = max(range(col, k), key=lambda r: abs(mat[r][col]))
        if abs(mat[pivot][col]) < 1e-12:
            return {"ok": False, "reason": "设计矩阵奇异（因子共线）"}
        mat[col], mat[pivot] = mat[pivot], mat[col]
        pv = mat[col][col]
        for r in range(k):
            if r == col:
                continue
            factor = mat[r][col] / pv
            for c in range(col, k + 1):
                mat[r][c] -= factor * mat[col][c]
    beta = [mat[i][k] / mat[i][i] for i in range(k)]
    fitted = [sum(beta[a] * X[i][a] for a in range(k)) for i in range(n)]
    resid = [float(y[i]) - fitted[i] for i in range(n)]
    mean_y = sum(y) / n
    ss_tot = sum((float(v) - mean_y) ** 2 for v in y)
    ss_res = sum(e * e for e in resid)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else None
    return {"ok": True, "intercept": beta[0],
            "coef": beta[1:], "resid_mean": sum(resid) / n,
            "resid_last": resid[-1], "r2": r2, "n": n}


class EventStudy:
    """事件日锚定的多窗口、分篮子事件研究。"""

    name = "event-study"

    def __init__(self, prices: Mapping[str, Any],
                 benchmark: Optional[str] = None,
                 windows: Optional[Sequence[Dict[str, Any]]] = None,
                 history_events: Optional[Sequence[Any]] = None,
                 base: str = "prev",
                 factors: Optional[Mapping[str, Any]] = None) -> None:
        """
        Args:
            prices: 价格数据（见 :func:`_normalize_prices`）。
            benchmark: 基准代码；None 表示用所有篮子成分等权。
            windows: 窗口定义 ``[{"id","start","end"}]``；默认 t0 / t1_t3 / t3_t20。
            history_events: 历史同类事件日；给了才算分位。
            base: ``prev``（事件前一日收盘，默认）或 ``event``（事件日收盘）。
            factors: 可选因子价格（同样格式），用于残差分解。
        """
        self.prices = _normalize_prices(prices)
        self.benchmark = benchmark
        self.windows = list(windows or DEFAULT_WINDOWS)
        self.history = [parse_day(d) for d in (history_events or [])]
        self.base = base if base in ("prev", "event") else "prev"
        self.factors = _normalize_prices(factors or {})

    # ── 单符号窗口收益
    def _ret(self, symbol: str, event_day: date, end_offset: int) -> Optional[float]:
        rows = self.prices.get(symbol)
        if not rows:
            return None
        idx = _index_on_or_before(rows, event_day)
        if idx is None:
            return None
        return _window_return(rows, idx, end_offset, self.base)

    # ── 篮子加权收益（默认等权）
    def _basket_ret(self, symbols: Sequence[str], weights: Optional[Sequence[float]],
                    event_day: date, end_offset: int) -> Tuple[Optional[float], int, List[str]]:
        vals: List[float] = []
        used: List[str] = []
        missing: List[str] = []
        for i, sym in enumerate(symbols):
            r = self._ret(sym, event_day, end_offset)
            if r is None:
                missing.append(sym)
                continue
            w = 1.0
            if weights and i < len(weights):
                w = float(weights[i])
            vals.append(r * w)
            used.append(sym)
        if not vals:
            return None, 0, missing
        total_w = sum((float(weights[i]) if weights and i < len(weights) else 1.0)
                      for i, s in enumerate(symbols) if s in used)
        if total_w == 0:
            return None, 0, missing
        return sum(vals) / total_w, len(used), missing

    def _benchmark_ret(self, baskets: Mapping[str, Any], event_day: date,
                       end_offset: int) -> Optional[float]:
        if self.benchmark:
            return self._ret(self.benchmark, event_day, end_offset)
        symbols: List[str] = []
        for spec in baskets.values():
            symbols.extend(spec if isinstance(spec, (list, tuple)) else spec.get("symbols") or [])
        uniq = list(dict.fromkeys(str(s) for s in symbols))
        ret, n, _ = self._basket_ret(uniq, None, event_day, end_offset)
        return ret if n else None

    def run(self, event_day: Any, baskets: Mapping[str, Any],
            decompose: bool = False) -> Dict[str, Any]:
        """算一次事件研究。

        Args:
            event_day: 事件日（交易日）。
            baskets: ``{篮子名: [符号...]}`` 或 ``{篮子名: {"symbols": [...], "weights": [...]}}``。
            decompose: 是否对每个篮子做因子回归（需要 ``factors``）。

        Returns:
            ``{event_day, windows, baskets, benchmark, decompose?, meta}``。
        """
        day = parse_day(event_day)
        specs: Dict[str, Dict[str, Any]] = {}
        for name, spec in (baskets or {}).items():
            if isinstance(spec, Mapping):
                specs[name] = {"symbols": [str(s) for s in spec.get("symbols") or []],
                               "weights": spec.get("weights")}
            else:
                specs[name] = {"symbols": [str(s) for s in spec or []], "weights": None}
        if not specs:
            return {"ok": False, "error": "baskets 为空", "event_day": day.isoformat()}

        bench_ret: Dict[str, Optional[float]] = {}
        for win in self.windows:
            bench_ret[win["id"]] = self._benchmark_ret(specs, day, int(win["end"]))

        rows: List[Dict[str, Any]] = []
        for name, spec in specs.items():
            item: Dict[str, Any] = {
                "name": name, "symbols": spec["symbols"],
                "returns": {}, "excess": {}, "pctile": {}, "missing": [],
            }
            for win in self.windows:
                wid, end = win["id"], int(win["end"])
                ret, n, missing = self._basket_ret(spec["symbols"], spec.get("weights"), day, end)
                item["returns"][wid] = None if ret is None else round(ret, 6)
                item["n"] = n
                if missing:
                    item["missing"] = sorted(set(item["missing"] + missing))
                base_ret = bench_ret.get(wid)
                item["excess"][wid] = (round(ret - base_ret, 6)
                                       if ret is not None and base_ret is not None else None)
                item["pctile"][wid] = self._pctile(spec, wid, end, ret)
            rows.append(item)

        out: Dict[str, Any] = {
            "ok": True,
            "event_day": day.isoformat(),
            "base": self.base,
            "windows": [dict(w, end=int(w["end"]), start=int(w.get("start", 0)))
                        for w in self.windows],
            "benchmark": {"symbol": self.benchmark or "equal_weight",
                          "returns": {k: (None if v is None else round(v, 6))
                                      for k, v in bench_ret.items()}},
            "baskets": rows,
            "meta": {
                "symbols": len(self.prices),
                "history_events": len(self.history),
                "factors": list(self.factors),
                "note": ("收益以事件前一日收盘为基准；分位样本 < "
                         f"{MIN_PCTILE_SAMPLE} 时不提供；越界窗口截到最近交易日"),
            },
        }
        if decompose and self.factors:
            out["decompose"] = self._decompose(specs, day)
        return out

    def _pctile(self, spec: Dict[str, Any], wid: str, end: int,
                current: Optional[float]) -> Optional[float]:
        if current is None or len(self.history) < MIN_PCTILE_SAMPLE:
            return None
        samples: List[float] = []
        for h in self.history:
            ret, _, _ = self._basket_ret(spec["symbols"], spec.get("weights"), h, end)
            if ret is not None:
                samples.append(ret)
        if len(samples) < MIN_PCTILE_SAMPLE:
            return None
        return round(sum(1 for s in samples if s <= current) / len(samples), 4)

    def _decompose(self, specs: Mapping[str, Dict[str, Any]],
                   day: date) -> List[Dict[str, Any]]:
        """篮子窗口收益对因子窗口收益做 OLS：ret = a + Σ b·factor + e。"""
        out: List[Dict[str, Any]] = []
        factor_names = list(self.factors)
        for name, spec in specs.items():
            rows: List[List[float]] = []
            y: List[float] = []
            for win in self.windows:
                if win["id"] == "t0":
                    continue
                end = int(win["end"])
                ret, n, _ = self._basket_ret(spec["symbols"], spec.get("weights"), day, end)
                fr: List[float] = []
                for f in factor_names:
                    frows = self.factors.get(f) or []
                    idx = _index_on_or_before(frows, day)
                    fr.append(_window_return(frows, idx, end, self.base)
                              if idx is not None else None)
                if ret is None or any(v is None for v in fr) or n == 0:
                    continue
                y.append(ret)
                rows.append([float(v) for v in fr])
            if len(y) < len(factor_names) + 2:
                out.append({"basket": name, "ok": False,
                            "reason": f"窗口样本不足（n={len(y)}）"})
                continue
            fit = _ols(y, rows)
            fit.update({"basket": name, "factors": factor_names})
            out.append(fit)
        return out


def load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="事件研究器：多窗口 + 分篮子超额 + 分位")
    ap.add_argument("--prices", required=True, help="价格 JSON：{symbol: [[date, close], ...]}")
    ap.add_argument("--event", required=True, help="事件日 YYYY-MM-DD")
    ap.add_argument("--baskets", required=True, help="篮子 JSON：{篮子名: [符号...]}")
    ap.add_argument("--benchmark", default=None, help="基准代码；省略=篮子成分等权")
    ap.add_argument("--history", default=None, help="历史同类事件日 JSON 数组（给分位）")
    ap.add_argument("--factors", default=None, help="因子价格 JSON（给残差分解）")
    ap.add_argument("--decompose", action="store_true", help="做因子回归分解")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    es = EventStudy(load_json(args.prices), benchmark=args.benchmark,
                    history_events=(load_json(args.history) if args.history else None),
                    factors=(load_json(args.factors) if args.factors else None))
    res = es.run(args.event, load_json(args.baskets), decompose=args.decompose)
    text = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        open(args.out, "w", encoding="utf-8").write(text)
        print(f"写入 {args.out}")
    else:
        print(text)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())