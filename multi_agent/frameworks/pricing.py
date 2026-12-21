"""定价充分性判定器：事件兑现后「市场到底计入多少」→ A / B / C。

为什么放进通用框架
------------------
「这条消息值多少？」在股票、商品、汇率、行业上都一样问法。差的只是篮子怎么定义、
基准取谁。所以这里只做**算术 + 判据**，价格与资金流由调用方注入：

    · 事件节点：调用方给节点表（提出/审议/通过/签署/生效），本模块只认日期与类型；
    · 兑现反应：复用 :class:`EventStudy` 的分篮子超额（相对基准，不看绝对涨跌）；
    · 钝化：同一事件的第 2、3 次播报，超额是否显著变小；
    · 资金流背离：资金还在进、价格不再响应 —— 这是「没定价完」的最直接证据。

三个结论（写死在代码里，避免每次换口径）
--------------------------------------
    A 定价结束   —— 兑现日相对基准几乎不动（或反向且被迅速吞掉），增量资金也不再进
    B 方向已定价 —— 方向对了，但时点/细则仍在消化（t0 平、t1_t3 起量，或资金流继续进）
    C 尚未充分   —— 兑现日大幅超预期波动，或转向后仍在扩大

口径与纪律
----------
- 超额 = 篮子收益 − 基准收益；**不报绝对涨跌**，基准没给就用篮子等权（与 EventStudy 同口径）；
- 分位样本 < 5 不给分位（沿用 EventStudy 的 ``MIN_PCTILE_SAMPLE``），缺就写「样本不足」；
- 每条结论都带 ``evidence``（判据逐条取值）与 ``limits``（这份判断做不到什么），
  判不了就返回 ``verdict="UNJUDGEABLE"`` 并说明缺哪一项。

只用标准库 + EventStudy；同样的输入跑两遍输出一致。
"""
from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .event_study import EventStudy, MIN_PCTILE_SAMPLE, parse_day

#: 判定阈值。改口径只改这里，不要在调用方散落魔数。
THRESHOLDS: Dict[str, Any] = {
    # 兑现日「几乎不动」：t0 与 t1_t3 的超额绝对值都低于此值
    "flat_abs": 0.005,
    # 「几乎不动」的分位区间（有历史样本时才用）
    "flat_pctile": (0.30, 0.70),
    # 「大幅波动」：t0 超额绝对值达到此值，或任一分位 ≥ 0.90 / ≤ 0.10
    "big_abs": 0.030,
    "big_pctile": 0.90,
    # 兑现后是否仍在扩大：t3_t20 超额绝对值 > t1_t3 的 1.5 倍
    "expand_ratio": 1.5,
    # 回吞：t1_t3 与 t0 反向且幅度达 t0 的此比例 → 事件日反应被否定
    "reversal_ratio": 0.5,
    # 资金流背离：资金流窗口累计为正，且价格超额在 flat 区间
    "flow_window": 5,
    "flow_z": 1.0,
    # 钝化：第 n 次播报超额绝对值 / 第 1 次 < 此比例 → 判钝化
    "dull_ratio": 0.5,
    # 冲击显著性：t0 超额 / 事前 60 日超额日波动 σ（不看绝对阈值，看相对自己平时的波动）
    "shock_sigma_window": 60,
    "shock_strong": 2.0,
    "shock_weak": 1.0,
    # 熵：三段**等长**窗口（交易日偏移）：事前 20 日 / 兑现后 20 日 / 再后 20 日。
    # 不等长会让谱熵不可比（熵对样本长度敏感），宁可三段都取 20。
    "entropy_pre": (-20, -1),
    "entropy_post": (0, 19),
    "entropy_late": (20, 39),
    # 熵变大到可判（归一化熵 0~1）：|Δ| ≥ 此值才算结构真的动了
    "entropy_move": 0.05,
}

#: 节点类型 → 它主要改「概率」还是「幅度」。提出/审议改概率，通过/签署/生效改幅度。
NODE_KIND_DEFAULT = {
    "propose": "prob",
    "review": "prob",
    "pass": "magnitude",
    "sign": "magnitude",
    "effect": "magnitude",
}

VERDICTS = {
    "A": "定价结束，边际信息量衰减",
    "B": "方向已定价，细则/执行/时点仍有预期差",
    "C": "尚未充分定价，兑现日仍是主要风险点",
}


def _jacobi_eig(matrix: Sequence[Sequence[float]], iters: int = 60) -> List[float]:
    """对称矩阵特征值（Jacobi 旋转，纯 Python）。

    框架层不带 numpy 依赖，而谱熵需要完整特征谱（不能只求最大特征值），
    所以手写一个 n≤20 够用的 Jacobi。
    """
    n = len(matrix)
    a = [list(row) for row in matrix]
    for _ in range(iters):
        off = sum(abs(a[i][j]) for i in range(n) for j in range(i + 1, n))
        if off < 1e-12:
            break
        for p in range(n - 1):
            for q in range(p + 1, n):
                if abs(a[p][q]) < 1e-15:
                    continue
                theta = (a[q][q] - a[p][p]) / (2 * a[p][q])
                t = (1.0 if theta >= 0 else -1.0) / (abs(theta) + (theta * theta + 1) ** 0.5)
                c = 1.0 / (1 + t * t) ** 0.5
                s = t * c
                for k in range(n):
                    akp, akq = a[k][p], a[k][q]
                    a[k][p] = c * akp - s * akq
                    a[k][q] = s * akp + c * akq
                for k in range(n):
                    apk, aqk = a[p][k], a[q][k]
                    a[p][k] = c * apk - s * aqk
                    a[q][k] = s * apk + c * aqk
    return [a[i][i] for i in range(n)]


def _spectral_entropy(corr: Sequence[Sequence[float]]) -> Optional[float]:
    """归一化谱熵：相关矩阵特征值归一化后的 Shannon 熵 / ln(n)。

    读数：1 = 完全分散（无主导因子）；越低越抱团（单因子/少数因子主导）。
    事件线的用法：冲击后熵降 = 资金向一个叙事集中；熵升 = 结构被拆散。
    """
    n = len(corr)
    if n < 3:
        return None
    vals = [abs(v) for v in _jacobi_eig(corr) if abs(v) > 1e-9]
    if len(vals) < 2:
        return None
    total = sum(vals)
    ln_n = math.log(len(vals))
    ent = -sum((v / total) * math.log(v / total) for v in vals)
    return round(ent / ln_n, 4)


def _corr_matrix(series_list: Sequence[Sequence[float]]) -> Optional[List[List[float]]]:
    """等长收益序列 → 相关矩阵；长度不足返回 None。"""
    k = len(series_list)
    if k < 3:
        return None
    length = min(len(s) for s in series_list)
    if length < 8:
        return None
    trimmed = [list(s)[-length:] for s in series_list]
    means = [sum(s) / length for s in trimmed]
    sds = []
    for s, m in zip(trimmed, means):
        var = sum((x - m) ** 2 for x in s) / length
        sds.append(var ** 0.5)
    out = [[0.0] * k for _ in range(k)]
    for i in range(k):
        out[i][i] = 1.0
        for j in range(i + 1, k):
            if sds[i] == 0 or sds[j] == 0:
                vals = 0.0
            else:
                cov = sum((a - means[i]) * (b - means[j])
                          for a, b in zip(trimmed[i], trimmed[j])) / length
                vals = cov / (sds[i] * sds[j])
            out[i][j] = out[j][i] = vals
    return out


def _dist_entropy(returns: Sequence[float], bins: int = 8) -> Optional[float]:
    """单序列收益分布熵（分箱直方图，归一化到 0~1）。

    补谱熵的口径：谱熵看「标的间」有没有主导因子，分布熵看「自身波动」是否变无序。
    """
    if len(returns) < bins * 2:
        return None
    lo, hi = min(returns), max(returns)
    if hi <= lo:
        return None
    width = (hi - lo) / bins
    counts = [0] * bins
    for r in returns:
        counts[min(int((r - lo) / width), bins - 1)] += 1
    total = len(returns)
    p = [c / total for c in counts if c]
    ent = -sum(x * math.log(x) for x in p)
    return round(ent / math.log(bins), 4)


def _abs(v: Optional[float]) -> Optional[float]:
    return None if v is None else abs(float(v))


def _in_flat(excess: Optional[float], pctile: Optional[float],
             th: Mapping[str, Any]) -> Optional[bool]:
    """t0/t1_t3 是否属于「几乎不动」。None = 缺数据判不了。"""
    if excess is None:
        return None
    if abs(excess) >= float(th["flat_abs"]):
        return False
    lo, hi = th["flat_pctile"]
    if pctile is not None and not (lo <= float(pctile) <= hi):
        return False
    return True


def _is_big(excess: Optional[float], pctile: Optional[float],
            th: Mapping[str, Any]) -> bool:
    if excess is not None and abs(excess) >= float(th["big_abs"]):
        return True
    if pctile is not None:
        return float(pctile) >= float(th["big_pctile"]) or float(pctile) <= 1 - float(th["big_pctile"])
    return False


def _expand(t13: Optional[float], t320: Optional[float], th: Mapping[str, Any]) -> bool:
    """t3_t20 是否比 t1_t3 继续扩大（同向且倍数超阈值）。"""
    if t13 is None or t320 is None:
        return False
    if t13 == 0:
        return abs(t320) >= float(th["big_abs"])
    if t13 * t320 <= 0:
        return False  # 反向 = 回吞，不算扩大
    return abs(t320) >= abs(t13) * float(th["expand_ratio"])


def _flow_divergence(flows: Optional[Mapping[str, Any]], basket: str,
                     flat: Optional[bool], th: Mapping[str, Any]) -> Dict[str, Any]:
    """资金流背离：资金仍在进（累计为正且 z 超阈值），但价格超额在 flat 区间。

    ``flows`` 形如 ``{篮子名: [(YYYY-MM-DD, 净流入), ...]}``；单位由调用方保证一致
    （本模块只比较符号与相对量级，不做单位换算）。
    """
    out: Dict[str, Any] = {"usable": False, "inflow": None, "z": None, "divergent": None}
    series = (flows or {}).get(basket)
    if not series:
        out["reason"] = "无资金流序列"
        return out
    vals = [float(v) for _, v in series][-int(th["flow_window"]):]
    if len(vals) < int(th["flow_window"]):
        out["reason"] = f"资金流样本不足（{len(vals)} < {th['flow_window']}）"
        return out
    cum = sum(vals)
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    sd = var ** 0.5
    out.update({"usable": True, "cum": round(cum, 6),
                "inflow": cum > 0, "n": len(vals)})
    # z 用「当前值相对窗口内其余值的偏离」；窗口太短时 z 不可靠，只报符号
    if sd > 0:
        out["z"] = round((vals[-1] - mean) / sd, 4)
    if flat is None:
        out["divergent"] = None
    else:
        out["divergent"] = bool(flat and out["inflow"] and
                                (out["z"] is None or abs(out["z"]) >= float(th["flow_z"]) or
                                 len(vals) < 3))
    return out


class PricingGate:
    """事件兑现后的定价充分性判定。"""

    name = "pricing-gate"

    def __init__(self, prices: Mapping[str, Any],
                 benchmark: Optional[str] = None,
                 flows: Optional[Mapping[str, Any]] = None,
                 history_events: Optional[Sequence[Any]] = None,
                 thresholds: Optional[Mapping[str, Any]] = None,
                 cross_section: Optional[Sequence[str]] = None) -> None:
        """
        Args:
            prices: 价格（同 :class:`EventStudy`：``{sym: [(date, close), ...]}``）。
            benchmark: 基准代码；None = 篮子等权。
            flows: 资金流 ``{篮子名: [(date, value), ...]}``，可选。
            history_events: 同线历史事件日，用于分位与钝化。
            thresholds: 覆盖 :data:`THRESHOLDS` 的局部口径。
            cross_section: 算谱熵的横截面标的（≥3 个，建议 5~8 个同业），用 ``prices`` 里的代码。
        """
        self.es = EventStudy(prices, benchmark=benchmark, history_events=history_events)
        self.flows = dict(flows or {})
        self.history = [parse_day(d) for d in (history_events or [])]
        self.th = dict(THRESHOLDS)
        self.th.update(dict(thresholds or {}))
        self.prices = prices or {}
        self.cross_section = [str(s) for s in (cross_section or [])]
        self.benchmark = benchmark

    # ── 单事件判定
    def judge(self, event_day: Any, baskets: Mapping[str, Any],
              node: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """对一次事件兑现做判定。

        Args:
            event_day: 兑现日（交易日）。
            baskets: ``{篮子名: [符号...]}``（同 EventStudy）。
            node: 可选 ``{"label","kind"}``；kind ∈ prob/magnitude。

        Returns:
            ``{verdict, verdicts, basket, evidence, dull, flow, next_watch, limits, raw}``。
        """
        raw = self.es.run(event_day, baskets)
        if not raw.get("ok"):
            return {"verdict": "UNJUDGEABLE", "reason": raw.get("error") or "事件研究不可算",
                    "raw": raw}

        rows = raw.get("baskets") or []
        if not rows:
            return {"verdict": "UNJUDGEABLE", "reason": "篮子为空", "raw": raw}

        # 多篮子时取超额绝对值最大的那个作为主判对象（其余保留在 raw 里）
        def _score(row: Mapping[str, Any]) -> float:
            return max((_abs(row.get("excess", {}).get(w)) or 0.0)
                       for w in ("t0", "t1_t3", "t3_t20"))
        main = max(rows, key=_score)

        ex = main.get("excess") or {}
        pc = main.get("pctile") or {}
        t0, t13, t320 = ex.get("t0"), ex.get("t1_t3"), ex.get("t3_t20")
        flat = _in_flat(t13 if t13 is not None else t0,
                        pc.get("t1_t3") if pc.get("t1_t3") is not None else pc.get("t0"),
                        self.th)
        big = _is_big(t0, pc.get("t0"), self.th) or _is_big(t13, pc.get("t1_t3"), self.th)
        expand = _expand(t13, t320, self.th)
        flow = _flow_divergence(self.flows, str(main.get("name")), flat, self.th)
        # 「过后看之前」：先用量价确认到底有没有冲击（不是绝对阈值，是相对自己平时的波动），
        # 冲击确认之后再问熵怎么变——没冲击时熵的变化没有解释对象。
        shock = self._shock(main, event_day, t0, t13)
        entropy = self._entropy_track(event_day)

        # 「反向」与「回吞」：用户口径里「几乎不动或反向 = 已充分定价」，
        # 所以先判这两种，再谈大幅波动，否则会把一次与事件无关的下跌误判成重定价。
        expect = str(dict(node or {}).get("expect") or "").lower()
        against = bool(expect in ("up", "down") and t0 is not None and (
            (expect == "up" and t0 <= -float(self.th["flat_abs"])) or
            (expect == "down" and t0 >= float(self.th["flat_abs"]))))
        reversal = bool(t0 not in (None, 0) and t13 is not None and t0 * t13 < 0
                        and abs(t13) >= abs(t0) * float(self.th["reversal_ratio"]))
        follow = bool(t13 is not None and t320 is not None and t13 * t320 > 0
                      and abs(t320) >= abs(t13))

        evidence: List[Dict[str, Any]] = [
            {"key": "t0_excess", "value": t0, "threshold": f"|x|<{self.th['flat_abs']} 为不动"},
            {"key": "t1_t3_excess", "value": t13, "threshold": f"|x|≥{self.th['big_abs']} 为大波动"},
            {"key": "t3_t20_excess", "value": t320, "threshold": f"≥{self.th['expand_ratio']}×t1_t3 为扩大"},
            {"key": "pctile_t0", "value": pc.get("t0"),
             "threshold": f"样本≥{MIN_PCTILE_SAMPLE} 才给"},
            {"key": "flat", "value": flat},
            {"key": "big", "value": bool(big)},
            {"key": "expand", "value": bool(expand)},
            {"key": "expect", "value": expect or None},
            {"key": "against_expect", "value": against},
            {"key": "reversal", "value": reversal},
            {"key": "follow_through", "value": follow},
            {"key": "shock_level", "value": (shock or {}).get("level"),
             "threshold": f"|z|≥{self.th['shock_strong']} 强、≥{self.th['shock_weak']} 弱"},
            {"key": "entropy_pre", "value": (entropy or {}).get("pre")},
            {"key": "entropy_post", "value": (entropy or {}).get("post")},
            {"key": "entropy_late", "value": (entropy or {}).get("late")},
            {"key": "delta_entropy_post_pre", "value": (entropy or {}).get("delta_post_pre")},
            {"key": "delta_entropy_late_post", "value": (entropy or {}).get("delta_late_post")},
        ]
        if flow.get("usable"):
            evidence.append({"key": "flow_divergence", "value": flow.get("divergent"),
                             "cum": flow.get("cum"), "z": flow.get("z")})
        disp = self._dispersion_today(event_day)
        if disp.get("usable"):
            evidence.append({"key": "cross_dispersion", "value": disp.get("ratio"),
                             "today_std": disp.get("today_std"),
                             "pre_std": disp.get("pre_std"), "level": disp.get("level")})

        # ── 判据链：先冲击（有没有被定价的对象），再熵（抱团还是解开）
        # 读数方向（实测校正）：冲击把资金挤进同一叙事 → 谱熵**降**（抱团）；
        # 冲击被吸收 → 熵**回升**（抱团解除）。所以「熵降后回升」= 一次性计入，
        # 「熵降后不回升」= 资金还挤在同一叙事里，定价没完。
        shock_level = (shock or {}).get("level")
        ent = entropy or {}
        d1, d2 = ent.get("delta_post_pre"), ent.get("delta_late_post")
        move = float(self.th["entropy_move"])
        crowded = d1 is not None and d1 <= -move      # 冲击期抱团
        scattered = d1 is not None and d1 >= move     # 冲击把结构打散

        if flat is None and t0 is None:
            verdict, why = "UNJUDGEABLE", "兑现日窗口没有可算收盘价（价格未覆盖事件日）"
        elif shock_level == "none":
            disp = self._dispersion_today(event_day)
            if crowded and d2 is not None and d2 <= 0:
                verdict = "B"
                why = "兑现日无显著冲击（|z|<1），但同业已在抱团且未解开 → 结构在别处定价"
            elif flow.get("divergent"):
                verdict = "B"
                why = "无价量冲击，但资金仍在进、价格不响应 → 增量资金尚未定价"
            elif disp.get("usable") and disp.get("level") == "分化":
                verdict = "B"
                why = (f"兑现日无显著冲击（|z|<1），但横截面离散度是事前的 {disp.get('ratio')} 倍"
                       "→ 资金没有把它当统一叙事，而去别的方向，事件未被定价")
            elif ent.get("usable") and not crowded:
                verdict = "A"
                why = "兑现日无显著冲击（|z|<1），熵也稳定 → 已充分定价"
            else:
                # 熵窗口没走完（事件刚发生）就不谎称「熵未动」，如实标未判。
                verdict = "UNJUDGEABLE"
                why = ("兑现日无显著冲击（|z|<1）；熵需 20 个交易日窗口，"
                       f"现在判不了（{ent.get('reason')}）")
        elif crowded and d2 is not None and d2 > 0:
            verdict = "A"
            why = (f"冲击期同业抱团（熵降 {abs(d1) * 100:.1f}pp），随后抱团解除"
                   f"（回升 {d2 * 100:.1f}pp）→ 一次性计入，结构复原")
        elif crowded:
            verdict = "C"
            why = (f"冲击期抱团（熵降 {abs(d1) * 100:.1f}pp）且后续未解除"
                   "→ 资金仍挤在同一叙事，定价未完成")
        elif scattered:
            verdict = "B"
            why = (f"冲击后熵升 {d1 * 100:.1f}pp（结构被打散、资金分散）"
                   "→ 方向已计入，影响正在向同业扩散")
        elif against or reversal:
            verdict = "B"
            why = "冲击显著但方向与预期相反/次日回吞，方向已计入、幅度未定"
        else:
            verdict = "B"
            why = "有冲击但行业结构熵几乎未动 → 影响只落在主判篮子、尚未扩散到同业"

        # ── 钝化：同线历史事件的超额是否递减
        dull = self._dullness(event_day, baskets, main.get("name"))

        return {
            "verdict": verdict,
            "verdict_label": VERDICTS.get(verdict, ""),
            "reason": why,
            "event_day": raw.get("event_day"),
            "basket": main.get("name"),
            "benchmark": raw.get("benchmark", {}).get("symbol"),
            "node": dict(node or {}),
            "node_kind": dict(node or {}).get("kind") or NODE_KIND_DEFAULT.get(
                str(dict(node or {}).get("label") or ""), None),
            "evidence": evidence,
            "shock": shock,
            "entropy": entropy,
            "dispersion": disp,
            "dull": dull,
            "flow": flow,
            "next_watch": self._next_watch(verdict, node),
            "limits": self._limits(raw, main, flow, dull),
            "raw": raw,
        }

    # ── 冲击：先确认「有没有被定价的对象」
    def _common_days(self, symbols: Sequence[str]) -> List[str]:
        """多个标的共同的交易日（交集，升序）。"""
        sets = []
        for s in symbols:
            rows = self.prices.get(s) or []
            if rows:
                sets.append({str(d) for d, _ in rows})
        if not sets:
            return []
        return sorted(set.intersection(*sets))

    def _daily_returns(self, symbols: Sequence[str], days: Sequence[str]) -> Optional[List[float]]:
        """指定日期序列上、多标的等权的日收益。"""
        if len(days) < 2:
            return None
        out = [0.0] * (len(days) - 1)
        used = 0
        for s in symbols:
            close = {str(d): float(c) for d, c in (self.prices.get(s) or [])}
            if not all(d in close for d in days):
                continue
            used += 1
            for i in range(1, len(days)):
                p0, p1 = close[days[i - 1]], close[days[i]]
                if p0:
                    out[i - 1] += (p1 / p0 - 1.0)
        if not used:
            return None
        return [v / used for v in out]

    def _shock(self, main: Mapping[str, Any], event_day: Any,
               t0: Optional[float], t13: Optional[float]) -> Dict[str, Any]:
        """兑现日超额相对**它自己平时**的波动有多大（z），而不是相对一个绝对阈值。

        芯片平时日波动 2%，跌 2% 什么也没说明；银行平时 0.6%，跌 2% 是大事。
        尺度用事件前 ``shock_sigma_window`` 个交易日的超额日波动。
        """
        symbols = [str(s) for s in (main.get("symbols") or [])]
        if not symbols:
            return {"usable": False, "reason": "篮子为空"}
        bench = self.benchmark
        pool = list(dict.fromkeys(symbols + ([bench] if bench else [])))
        days = self._common_days(pool)
        try:
            ev = parse_day(event_day).isoformat()
        except ValueError:
            return {"usable": False, "reason": "事件日认不出"}
        past = [d for d in days if d < ev][-int(self.th["shock_sigma_window"]) - 1:]
        rets = self._daily_returns(symbols, past)
        if rets is None or len(rets) < 20:
            return {"usable": False,
                    "reason": f"事前样本不足（{0 if rets is None else len(rets)} < 20）"}
        if bench:
            bret = self._daily_returns([bench], past)
            if bret and len(bret) == len(rets):
                rets = [r - b for r, b in zip(rets, bret)]
        mean = sum(rets) / len(rets)
        sigma = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
        if sigma <= 0:
            return {"usable": False, "reason": "事前超额波动为 0"}
        z0 = None if t0 is None else round(float(t0) / sigma, 3)
        z13 = None if t13 is None else round(float(t13) / (sigma * (3 ** 0.5)), 3)
        z = max((abs(v) for v in (z0, z13) if v is not None), default=0.0)
        level = ("strong" if z >= float(self.th["shock_strong"])
                 else "weak" if z >= float(self.th["shock_weak"]) else "none")
        return {"usable": True, "sigma": round(sigma, 5), "n": len(rets),
                "z_t0": z0, "z_t1_t3": z13, "z_max": round(z, 3), "level": level}

    # ── 熵：冲击之后，结构是被吸收还是还在重排
    def _entropy_track(self, event_day: Any) -> Dict[str, Any]:
        """三段熵轨迹：事前（t-20..t-1）/ 兑现后（t0..t+3）/ 后续（t+3..t+20）。

        口径：横截面（``cross_section``，建议 5~8 个同业）日收益相关矩阵的特征值谱熵，
        归一化到 0~1。**冲击时熵降不升**：宏观/政策冲击把资金挤进同一个叙事，
        第一特征值吃撑、谱熵下降（抱团）；冲击被吸收后熵回升（抱团解除）。
        横截面不足 3 个标的时不可用，不编一个假的熵。
        """
        cross = [s for s in self.cross_section if self.prices.get(s)]
        if len(cross) < 3:
            return {"usable": False,
                    "reason": f"横截面只有 {len(cross)} 个标的（<3），谱熵不可算"}
        days = self._common_days(cross)
        try:
            ev = parse_day(event_day).isoformat()
        except ValueError:
            return {"usable": False, "reason": "事件日认不出"}
        idx = days.index(ev) if ev in days else sum(1 for d in days if d < ev) - 1
        if idx < 5:
            return {"usable": False, "reason": f"事件日历史太短（idx={idx}）"}

        def _seg_returns(symbol: str, start: int, end: int) -> Optional[List[float]]:
            close = {str(d): float(c) for d, c in (self.prices.get(symbol) or [])}
            a = max(0, idx + start)
            b = min(len(days), idx + end + 1)
            prices_seg = [close[d] for d in days[a:b] if d in close]
            if len(prices_seg) < 3:
                return None
            return [prices_seg[i] / prices_seg[i - 1] - 1.0
                    for i in range(1, len(prices_seg)) if prices_seg[i - 1]]

        out: Dict[str, Any] = {"usable": False, "n_symbols": len(cross), "index": idx}
        for key in ("pre", "post", "late"):
            start, end = self.th[f"entropy_{key}"]
            mat = [_seg_returns(s, int(start), int(end)) for s in cross]
            if any(m is None for m in mat):
                out["reason"] = f"{key} 窗口内有标的缺价"
                continue
            corr = _corr_matrix(mat)
            out[key] = _spectral_entropy(corr) if corr else None
        if all(out.get(k) is not None for k in ("pre", "post", "late")):
            out["usable"] = True
            out["delta_post_pre"] = round(out["post"] - out["pre"], 4)
            out["delta_late_post"] = round(out["late"] - out["post"], 4)
            out["note"] = ("熵=相关矩阵特征值谱熵/log(n)，1 为完全分散；"
                            "Δ(post-pre)<0 是冲击把资金挤成抱团，Δ(late-post)>0 是抱团开始解开")
        return out

    # ── 单日横截面离散度：熵窗口没走完时的即时代理
    def _dispersion_today(self, event_day: Any) -> Dict[str, Any]:
        """事件日横截面离散度：各标的「相对基准当日超额」的离散程度。

        为什么要有这一层：谱熵要 20 个交易日窗口，事件当天必然算不出来。
        用单日超额离散度做事前 20 日均值的倍数做即时代理：
        显著放大 = 资金分化（有人被定价、有人没被定价），不是统一叙事。
        """
        cross = [s for s in self.cross_section if self.prices.get(s)]
        bench = self.benchmark
        if len(cross) < 3:
            return {"usable": False, "reason": f"横截面 {len(cross)} 个标的（<3）"}
        pool = list(dict.fromkeys(cross + ([bench] if bench else [])))
        days = self._common_days(pool)
        try:
            ev = parse_day(event_day).isoformat()
        except ValueError:
            return {"usable": False, "reason": "事件日认不出"}
        if ev not in days:
            return {"usable": False, "reason": f"事件日 {ev} 不在共同交易日里"}
        idx = days.index(ev)
        if idx < 21:
            return {"usable": False, "reason": f"事前不足 20 日（idx={idx}）"}

        def _day_excess(i: int) -> Optional[List[float]]:
            out: List[float] = []
            for s in cross:
                close = {str(d): float(c) for d, c in (self.prices.get(s) or [])}
                if days[i - 1] not in close or days[i] not in close:
                    return None
                r = close[days[i]] / close[days[i - 1]] - 1.0
                if bench:
                    bclose = {str(d): float(c) for d, c in (self.prices.get(bench) or [])}
                    if days[i - 1] not in bclose or days[i] not in bclose:
                        return None
                    r -= bclose[days[i]] / bclose[days[i - 1]] - 1.0
                out.append(r)
            return out

        def _std(vals: Sequence[float]) -> float:
            m = sum(vals) / len(vals)
            return (sum((v - m) ** 2 for v in vals) / len(vals)) ** 0.5

        today = _day_excess(idx)
        if today is None:
            return {"usable": False, "reason": "事件日有标的缺价"}
        hist = [_day_excess(i) for i in range(max(1, idx - 20), idx)]
        hist = [h for h in hist if h]
        if len(hist) < 10:
            return {"usable": False, "reason": f"事前可用 {len(hist)} 天（<10）"}
        today_std = _std(today)
        pre_std = sum(_std(h) for h in hist) / len(hist)
        ratio = None if pre_std == 0 else round(today_std / pre_std, 3)
        level = ("分化" if ratio is not None and ratio >= 1.5
                 else "同步" if ratio is not None and ratio <= 0.7 else "常态")
        return {"usable": True, "today_std": round(today_std, 5),
                "pre_std": round(pre_std, 5), "ratio": ratio, "level": level,
                "n_symbols": len(cross),
                "note": "单日横截面超额离散度 / 事前 20 日均值；≥1.5 分化、≤0.7 同步"}

    # ── 钝化
    def _dullness(self, event_day: Any, baskets: Mapping[str, Any],
                  basket: Optional[str]) -> Dict[str, Any]:
        """同线历史事件按时间排序，看超额是否递减（第 2、3 次明显变小）。"""
        if not self.history:
            return {"usable": False, "reason": "无同线历史事件"}
        days = sorted(set(self.history))
        series: List[Dict[str, Any]] = []
        for d in days:
            res = self.es.run(d, {basket or "main": baskets.get(basket or "", [])}
                              if basket else baskets)
            if not res.get("ok"):
                continue
            rows = res.get("baskets") or []
            row = next((r for r in rows if r.get("name") == (basket or "")), rows[0] if rows else None)
            if not row:
                continue
            t13 = (row.get("excess") or {}).get("t1_t3")
            if t13 is None:
                continue
            series.append({"event_day": res.get("event_day"),
                           "excess_t1_t3": round(float(t13), 6)})
        if len(series) < 2:
            return {"usable": False, "reason": f"可用历史事件 {len(series)} 条（<2）",
                    "series": series}
        last = abs(series[-1]["excess_t1_t3"])
        first = abs(series[0]["excess_t1_t3"])
        ratio = (last / first) if first else None
        return {
            "usable": True,
            "series": series,
            "ratio": None if ratio is None else round(ratio, 4),
            "dulled": None if ratio is None else ratio < float(self.th["dull_ratio"]),
            "note": "ratio < dull_ratio 视为钝化（后次冲击明显变小）",
        }

    # ── 下一个该盯什么
    def _next_watch(self, verdict: str, node: Optional[Mapping[str, Any]]) -> Dict[str, str]:
        kind = dict(node or {}).get("kind")
        if verdict == "A":
            return {"what": "同线慢变量", "why": "兑现日已无超额，边际信息量来自持续性读数（订单/价格/库存）而非新消息"}
        if verdict == "B":
            return {"what": "细则与执行节点", "why": "方向已计入，剩下的是生效范围、执行口径与时点"}
        return {"what": "接手的宏观线", "why": "个股/板块层面的重估未完成，风险预算由流动性与分母端决定"}

    # ── 局限
    def _limits(self, raw: Mapping[str, Any], main: Mapping[str, Any],
                flow: Mapping[str, Any], dull: Mapping[str, Any]) -> List[str]:
        out: List[str] = []
        pc = main.get("pctile") or {}
        if all(v is None for v in pc.values()):
            out.append(f"分位不可用：同线历史事件不足 {MIN_PCTILE_SAMPLE} 条，只能靠绝对阈值判大小")
        if not flow.get("usable"):
            out.append(f"资金流未接入：{flow.get('reason')}，钝化只看了价格")
        if not dull.get("usable"):
            out.append(f"钝化未判：{dull.get('reason')}，同线多次播报的递减无法验证")
        if raw.get("benchmark", {}).get("symbol") == "equal_weight":
            out.append("基准为篮子等权：无法剥离风格/市值暴露，超额里含『谁涨得多』的成分")
        missing = [m for m in (main.get("missing") or [])]
        if missing:
            out.append(f"篮子内缺价：{', '.join(missing)}")
        out.append("未做因子分解：事件日往往叠加同类消息，超额不等于该事件独占的定价")
        return out