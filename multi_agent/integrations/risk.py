"""风控官（RiskManager）与审计师（Auditor）：RISK_BRIEF v2.0 ⇄ AUDIT_VERDICT v2.0。

两个角色**只用结构化文本通信**，不共享内存对象：风控官出 `RISK_BRIEF`，
审计师回 `AUDIT_VERDICT`。协议细节见 docs/RISK_PROTOCOL.md。

设计约束（对应需求文档）
------------------------
- 硬计算（波动率、回撤、流动性、相关性、保证金）用纯 Python / numpy，**不依赖大模型**；
- 大模型只允许用于 `evidence` / `reason` 这类文字归纳，通过 `llm=` 显式注入，
  默认关闭（零 token）；
- 期货侧做多/做空**同一套流动性检查**（流动性对双边都重要）；
- 风控官的硬否决（HARD_VETO）触发后，审计师必须能将 `veto_triggered=false` 的漏报纠正为 REJECT。

数据契约（`RiskManager.generate_report(data)`）
--------------------------------------------
```
{
  "asset_class": "equity" | "futures" | "both",
  "as_of": "2026-11-21",
  "indices": {"沪深300": {"code": "000300.SH", "close": [..], "breadth": 0.55}, ...},
  "market": {"breadth": 0.28, "rotation_days": 2.1, "volume": 1.2e6,
             "spread_bps": 8, "slippage_pct": 0.08, "exit_hours": 6,
             "position_notional": 1e7},
  "futures": {"oi_change_1d": -0.12, "oi_change_5d": -0.2,
              "basis": "contango 0.5%", "delivery_days": 12,
              "margin_ratio": 0.55, "margin_call_distance": 0.18},
  "structure": {"corr_state": "broken", "leadership": "unclear",
                "pairs": "low", "mean_reversion": "broken"},
  "proposal": {"side": "long", "action": "full_open", "model": "trend", "positions": 1},
  "valuation_extreme": false
}
```
字段缺失不会报错：缺失项按"未提供"处理，并在 brief 的 evidence 里写明，**不猜数**。
"""
from __future__ import annotations

import math
import re
import statistics
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

RISK_BRIEF_VERSION = "v2.0"
AUDIT_VERDICT_VERSION = "v2.0"

SIGNAL_ORDER = {"normal": 0, "warning": 1, "danger": 2, "crisis": 3}
ACTION_ORDER = {"full_open": 0, "open": 0, "add": 0, "reduce_30": 1, "reduce_50": 2,
                "flat_only": 3, "forced_liquidation": 4}

#: 股票侧要求覆盖的五大关键指数；缺哪个只在 evidence 里点名，不补假数据
FIVE_INDICES = (
    ("沪深300", "000300.SH"), ("中证500", "000905.SH"),
    ("中证1000", "000852.SH"), ("国证2000", "399303.SZ"),
    ("上证50", "000016.SH"),
)

#: 风控官在 Hub 上对外提供的动作（审计师侧是 auditor:review_brief）
RISK_ACTIONS = ("brief",)

#: 风控官不得跳过的硬否决（与需求文档 E 节一一对应）
VETO_RULES = (
    "regime=panic 且提案做多/满仓",
    "regime=choppy 且 structure_chaos>0.7 且模型为趋势跟踪",
    "五大指数 ≥3 个 danger 且提案满仓",
    "期货 liquidity=frozen 或 margin_call_distance<3%",
    "交割<5天且未平仓且提案加仓",
    "相关性 broken 且提案多品种分散",
    "保证金占用>80%",
)


# ═══════════════════════════════════════════ 数值工具（不依赖 LLM）
def _nums(x: Any) -> List[float]:
    out: List[float] = []
    for v in x or []:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def _mean(xs: Iterable[float]) -> Optional[float]:
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def _stdev(xs: Iterable[float]) -> Optional[float]:
    xs = list(xs)
    return statistics.pstdev(xs) if len(xs) >= 2 else None


def _returns(close: Sequence[float], n: int = 20) -> List[float]:
    c = _nums(close)[-(n + 1):]
    return [c[i] / c[i - 1] - 1 for i in range(1, len(c)) if c[i - 1]]


def _vol_pct(close: Sequence[float], window: int = 20, lookback: int = 250) -> Optional[float]:
    """20 日波动率在近 lookback 日中的分位（0-1）；不足数据返回 None。"""
    c = _nums(close)
    if len(c) < window + 2:
        return None
    series: List[float] = []
    for end in range(window, len(c)):
        seg = c[max(0, end - lookback - window):end + 1]
        r = _returns(seg, window)
        v = _stdev(r)
        if v is not None:
            series.append(v)
    if len(series) < 2:
        return None
    latest = series[-1]
    return sum(1 for v in series if v <= latest) / len(series)


def _ret_n(close: Sequence[float], n: int = 20) -> Optional[float]:
    c = _nums(close)
    if len(c) < n + 1 or not c[-n - 1]:
        return None
    return c[-1] / c[-n - 1] - 1


def _ma(close: Sequence[float], n: int) -> Optional[float]:
    c = _nums(close)
    return sum(c[-n:]) / n if len(c) >= n else None


def _max_drawdown(close: Sequence[float]) -> Optional[float]:
    c = _nums(close)
    if len(c) < 2:
        return None
    peak, mdd = c[0], 0.0
    for v in c:
        peak = max(peak, v)
        if peak:
            mdd = min(mdd, v / peak - 1)
    return mdd


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _fmt(v: Optional[float], nd: int = 2, suffix: str = "") -> str:
    return "—" if v is None else f"{v:.{nd}f}{suffix}"


# ═══════════════════════════════════════════ 指数打分（需求 B 节）
def score_index(close: Sequence[float], breadth: Optional[float]) -> Dict[str, Any]:
    """对单个指数独立打分 0-100；返回 score / signal / detail。"""
    c = _nums(close)
    if not c:
        return {"score": 0, "signal": "normal", "detail": "无价格数据"}

    score, parts = 0, []
    last = c[-1]
    for span, pts in ((60, 20), (120, 20), (250, 20)):
        ma = _ma(c, span)
        if ma is not None and last < ma:
            score += pts
            parts.append(f"跌破{span}日")
    r20 = _ret_n(c, 20)
    if r20 is not None:
        if r20 < 0:
            score += 15
            parts.append(f"20d {r20:.1%}")
        if r20 < -0.05:
            score += 15
            parts.append("20d<-5%")
    volp = _vol_pct(c)
    if volp is not None:
        if volp > 0.8:
            score += 15
            parts.append(f"vol {volp:.0%}ile")
        if volp > 0.9:
            score += 15
            parts.append("vol>90%ile")
    if breadth is not None and breadth < 0.4:
        score += 15
        parts.append(f"广度 {breadth:.0%}")

    score = min(100, score)
    signal = ("crisis" if score > 90 else "danger" if score > 80
              else "warning" if score > 60 else "normal")
    vol_s = f"vol={volp * 100:.0f}%ile" if volp is not None else "vol=—"
    dd = _max_drawdown(c)
    dd_s = f"dd={dd * 100:.1f}%" if dd is not None else "dd=—"
    detail = ", ".join(parts) or "均线之上、动量为正"
    return {"score": score, "signal": signal,
            "detail": f"{vol_s}, {dd_s}, {detail}",
            "vol_pct": volp, "drawdown": dd}


# ═══════════════════════════════════════════ 风控官
class RiskManager:
    """生成 `RISK_BRIEF v2.0`。

    `llm` 只用于 evidence / reason 的文字归纳（可选、默认关闭）；
    任何数值判定都不经过它。
    """

    def __init__(self, llm: Optional[Callable[[str], str]] = None) -> None:
        self.llm = llm

    # ---------------- 主入口 ----------------
    def generate_report(self, data: Dict[str, Any]) -> str:
        fields = self.analyze(data or {})
        return render_brief(fields)

    # ---------------- 判定 ----------------
    def analyze(self, data: Dict[str, Any]) -> Dict[str, Any]:
        indices = self._indices(data)
        market = dict(data.get("market") or {})
        futures = dict(data.get("futures") or {})
        structure = dict(data.get("structure") or {})
        proposal = dict(data.get("proposal") or {})
        asset_class = str(data.get("asset_class") or "equity")
        as_of = str(data.get("as_of") or datetime.now(timezone.utc).isoformat(timespec="seconds"))

        # 1) 指数
        idx_rows: List[Dict[str, Any]] = []
        for name, item in indices.items():
            item = dict(item or {})
            scored = score_index(item.get("close") or [], item.get("breadth"))
            idx_rows.append({"name": name, "code": item.get("code") or "",
                             "signal": scored["signal"], "metric": scored["detail"],
                             "score": scored["score"]})
        signals = [SIGNAL_ORDER[r["signal"]] for r in idx_rows] or [0]
        ordered = sorted(signals, reverse=True)
        # 需求 B：按最差的两个指数定级 —— 两个最差里较低的那个就是汇总级别，
        # 因此只有 ≥2 个指数同档才会报该档；只填一个指数时就用它自己。
        aggregate = _sig_name(ordered[1]) if len(ordered) >= 2 else _sig_name(ordered[0])
        danger_count = sum(1 for s in signals if s >= 2)

        # 2) 流动性
        liquidity = self._liquidity(market, futures, asset_class)
        # 3) 结构
        struct = self._structure(structure, market, futures)
        # 4) 市场状态
        regime = self._regime(idx_rows, market, struct, data)
        # 5) 仓位约束
        risk_score = self._risk_score(idx_rows, liquidity, struct, regime)
        veto, veto_reason = self._veto(regime, struct, liquidity, idx_rows, proposal,
                                       futures, data)
        action = self._action(risk_score, veto, futures)
        constraints = self._constraints(asset_class, risk_score, veto)

        notes: List[str] = []
        if asset_class in ("equity", "both") and len(idx_rows) < len(FIVE_INDICES):
            have = {r["name"] for r in idx_rows}
            missing = [n for n, _ in FIVE_INDICES if n not in have]
            notes.append("五大指数未填全，缺 " + "、".join(missing))

        evidence = self._evidence(regime, struct, liquidity, idx_rows, notes)
        reason = self._reason(action, risk_score, veto, regime, liquidity, struct)

        return {
            "sender": "risk_manager", "recipient": "auditor",
            "asset_class": asset_class, "timestamp": as_of,
            "regime": {"state": regime["state"], "choppy_score": round(regime["choppy"], 2),
                       "evidence": evidence},
            "indices": idx_rows,
            "aggregate_signal": aggregate,
            "danger_count": danger_count,
            "market_breadth": _safe_float(market.get("breadth")),
            "sector_rotation_speed": _safe_float(market.get("rotation_days")),
            "liquidity": liquidity,
            "structure": struct,
            "position_constraints": constraints,
            "veto": {"triggered": bool(veto), "reason": veto_reason},
            "summary": {"risk_score": int(round(risk_score)), "action": action,
                        "reason": reason},
            "data_notes": notes + [n for n in (regime.get("note"), liquidity.get("note"),
                                               struct.get("note")) if n],
        }

    # ---------------- 分部 ----------------
    @staticmethod
    def _indices(data: Dict[str, Any]) -> Dict[str, Any]:
        raw = data.get("indices")
        if isinstance(raw, dict):
            return raw
        out: Dict[str, Any] = {}
        for item in raw or []:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"])] = item
        return out

    @staticmethod
    def _liquidity(market: Dict[str, Any], futures: Dict[str, Any],
                   asset_class: str) -> Dict[str, Any]:
        volume = _safe_float(market.get("volume"))
        spread = _safe_float(market.get("spread_bps"))
        slippage = _safe_float(market.get("slippage_pct"))
        exit_hours = _safe_float(market.get("exit_hours"))
        notes: List[str] = []

        # 需求 C.1：没给退出时间就按"一天最多吃掉 10% 成交额"估算；期货按 4 小时/日折算
        if exit_hours is None:
            turnover = _safe_float(market.get("daily_turnover"))
            notional = _safe_float(market.get("position_notional"))
            if turnover and notional is not None and turnover > 0:
                exit_hours = round(notional / (turnover * 0.1) * 4, 1)
                notes.append(f"退出时间按 10% 冲击估算 {exit_hours:.1f}h")

        state = "sufficient"
        if volume is not None and volume <= 0:
            state = "frozen"
        elif exit_hours is not None and exit_hours > 24:
            state = "frozen"
        elif (spread is not None and spread > 20) or (exit_hours is not None and exit_hours > 8):
            state = "tight"

        oi1 = _safe_float(futures.get("oi_change_1d"))
        oi5 = _safe_float(futures.get("oi_change_5d"))
        streak = _safe_float(futures.get("oi_down_streak"))
        ret5 = _safe_float(market.get("ret_5d"))
        # 需求 C.2：OI 连续下降（默认看 5d，也接受显式连续天数）+ 价格涨 → 空头回补驱动
        divergence = bool(((oi5 is not None and oi5 < 0) or (streak is not None and streak >= 3))
                          and ret5 is not None and ret5 > 0)
        if divergence:
            notes.append("持仓量降 + 价格涨：空头回补驱动，不可持续")
        basis_change = _safe_float(futures.get("basis_change_pct"))
        if basis_change is not None and abs(basis_change) > 0.5:
            notes.append(f"基差突变 {basis_change:+.1f}%（>0.5% 视为结构风险）")
        delivery = _safe_float(futures.get("delivery_days"))
        if delivery is not None and delivery < 7:
            notes.append(f"距交割 {delivery:.0f} 天（<7 天需移仓或平仓）")
        if oi5 is not None and oi5 < 0:
            notes.append(f"持仓量 5d {oi5:+.0%}，资金在撤")
        margin_ratio = _safe_float(futures.get("margin_ratio"))
        margin_gap = _safe_float(futures.get("margin_call_distance"))
        if margin_ratio is not None and margin_ratio > 0.6:
            notes.append(f"保证金占用 {margin_ratio:.0%}（>60% warning）")
        if margin_gap is not None and margin_gap < 0.03:
            notes.append(f"距追保 {margin_gap:.1%}（<3% 强制减仓）")
        if asset_class == "equity" and not futures:
            notes.append("股票侧未填期货字段，流动性权重下调")

        return {
            "avg_daily_volume": volume,
            "bid_ask_spread_bps": spread,
            "slippage_1pct_order": slippage,
            "exit_time_estimate_hours": exit_hours,
            "state": state,
            "futures": {
                "oi_change_1d": oi1, "oi_change_5d": oi5,
                "oi_price_divergence": divergence,
                "basis_risk": futures.get("basis") or "normal",
                "basis_change_pct": basis_change,
                "oi_down_streak": streak,
                "delivery_proximity": _safe_float(futures.get("delivery_days")),
                "margin_ratio_current": margin_ratio,
                "margin_call_distance": margin_gap,
            },
            "note": "；".join(notes) or None,
        }

    @staticmethod
    def _structure(structure: Dict[str, Any], market: Dict[str, Any],
                   futures: Dict[str, Any]) -> Dict[str, Any]:
        corr = str(structure.get("corr_state") or market.get("corr_state") or "stable")
        leadership = str(structure.get("leadership") or "clear")
        pairs = str(structure.get("pairs") or "high")
        mean_rev = str(structure.get("mean_reversion") or "working")
        rotation = _safe_float(market.get("rotation_days"))
        pairs_sigma = _safe_float(structure.get("pairs_spread_sigma"))
        # 需求 D：配对 spread 突破 2σ 且不回归 → 配对关系失效
        pairs_broken = bool(pairs_sigma is not None and abs(pairs_sigma) >= 2
                            and mean_rev in ("broken", "working"))

        rotation_inv = 0.0 if rotation is None else _clamp((10 - rotation) / 10)
        breakdown = 1.0 if leadership == "unclear" else 0.0
        if rotation is not None and rotation < 5 and leadership == "unclear":
            breakdown = 1.0
        corr_break = {"broken": 1.0, "diverging": 0.5, "converging": 0.5}.get(corr, 0.0)
        if pairs_broken:
            corr_break = max(corr_break, 1.0)
        chaos = _clamp(rotation_inv * 0.3 + breakdown * 0.3 + corr_break * 0.4)

        notes = []
        if corr == "broken":
            notes.append("相关性矩阵 broken：结构失效")
        if pairs_broken:
            notes.append(f"配对 spread 突破 {abs(pairs_sigma):.1f}σ 未回归：配对结构 broken")
        elif pairs == "low":
            notes.append("配对可交易性 low")
        if mean_rev == "broken":
            notes.append("均值回归失效")

        return {"corr_state": corr, "leadership": leadership,
                "pairs": "broken" if pairs_broken else pairs,
                "mean_reversion": mean_rev, "chaos": round(chaos, 3),
                "rotation_inv": round(rotation_inv, 3), "pairs_sigma": pairs_sigma,
                "note": "；".join(notes) or None}

    @staticmethod
    def _regime(rows: List[Dict[str, Any]], market: Dict[str, Any],
                struct: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        volp = max([r.get("score", 0) for r in rows] or [0])
        # 用第一个指数的 vol 分位代表市场波动（缺失就退回分数）
        first_vol = None
        indices = data.get("indices") or {}
        if isinstance(indices, dict):
            for item in indices.values():
                first_vol = _vol_pct((item or {}).get("close") or [])
                if first_vol is not None:
                    break
        vol_level = first_vol if first_vol is not None else volp / 100
        rotation = _safe_float(market.get("rotation_days"))
        ret5 = _safe_float(market.get("ret_5d"))
        corr = struct["corr_state"]

        note = None
        if vol_level > 0.9 and (ret5 is not None and ret5 < 0) and corr in ("broken", "converging"):
            state = "panic"
        elif vol_level < 0.3 and (ret5 is not None and ret5 > 0.05) and data.get("valuation_extreme"):
            state = "euphoria"
        elif vol_level < 0.6 and rotation is not None and rotation > 10 and struct["leadership"] == "clear":
            state = "trending"
        elif 0.5 <= vol_level <= 0.85 and rotation is not None and rotation < 5:
            state = "choppy"
        else:
            state = "unknown"
            note = "信号互相矛盾（波动/轮动/结构不同向），按 unknown 处理"

        choppy = _clamp(0.4 * (1 - min(rotation or 10, 10) / 10)
                        + 0.3 * (1 if struct["leadership"] == "unclear" else 0)
                        + 0.3 * struct["chaos"])
        return {"state": state, "choppy": choppy, "note": note,
                "vol_level": vol_level}

    @staticmethod
    def _risk_score(rows: List[Dict[str, Any]], liquidity: Dict[str, Any],
                    struct: Dict[str, Any], regime: Dict[str, Any]) -> float:
        scores = sorted([r.get("score", 0) for r in rows] or [0], reverse=True)
        index_risk = sum(scores[:2]) / len(scores[:2])
        liq = {"sufficient": 0, "tight": 55, "frozen": 100}.get(liquidity["state"], 50)
        regime_risk = {"panic": 100, "choppy": 60, "unknown": 50,
                       "euphoria": 40, "trending": 15}.get(regime["state"], 50)
        return _clamp(0.35 * index_risk + 0.25 * liq
                      + 0.2 * struct["chaos"] * 100 + 0.2 * regime_risk, 0, 100)

    @staticmethod
    def _veto(regime: Dict[str, Any], struct: Dict[str, Any], liquidity: Dict[str, Any],
              rows: List[Dict[str, Any]], proposal: Dict[str, Any],
              futures: Dict[str, Any], data: Dict[str, Any]) -> Tuple[bool, str]:
        action = str(proposal.get("action") or "full_open")
        side = str(proposal.get("side") or "long")
        model = str(proposal.get("model") or "trend")
        positions = int(proposal.get("positions") or 1)
        danger = sum(1 for r in rows if SIGNAL_ORDER.get(r.get("signal"), 0) >= 2)
        full = ACTION_ORDER.get(action, 0) <= 0

        reasons: List[str] = []
        if regime["state"] == "panic" and side == "long" and full:
            reasons.append("regime=panic 且提案做多/满仓")
        if (regime["state"] == "choppy" and struct["chaos"] > 0.7
                and model in ("trend", "trend_following")):
            reasons.append("choppy + 结构混沌>0.7 + 趋势模型")
        if danger >= 3 and full:
            reasons.append(f"{danger} 个指数 danger 且提案满仓")
        if liquidity["state"] == "frozen":
            reasons.append("流动性 frozen")
        margin_gap = liquidity["futures"].get("margin_call_distance")
        if margin_gap is not None and margin_gap < 0.03:
            reasons.append(f"距追保 {margin_gap:.1%}<3%")
        delivery = liquidity["futures"].get("delivery_proximity")
        pos_open = bool(data.get("position_open", True))
        if delivery is not None and delivery < 5 and pos_open and action in ("add", "full_open", "open"):
            reasons.append(f"交割 {delivery:.0f} 天<5 且提案加仓")
        if struct["corr_state"] == "broken" and positions > 1:
            reasons.append("相关性 broken 且多品种分散")
        margin_ratio = liquidity["futures"].get("margin_ratio_current")
        if margin_ratio is not None and margin_ratio > 0.8:
            reasons.append(f"保证金占用 {margin_ratio:.0%}>80%")

        return (bool(reasons), "；".join(reasons))

    @staticmethod
    def _action(score: float, veto: bool, futures: Dict[str, Any]) -> str:
        gap = _safe_float(futures.get("margin_call_distance"))
        if veto and gap is not None and gap < 0.03:
            return "forced_liquidation"
        if veto:
            return "flat_only"
        if score >= 85:
            return "flat_only"
        if score >= 70:
            return "reduce_50"
        if score >= 50:
            return "reduce_30"
        return "full_open"

    @staticmethod
    def _constraints(asset_class: str, score: float, veto: bool) -> Dict[str, Any]:
        max_pos = 100 - int(score * 0.7)
        if veto:
            max_pos = 0
        return {
            "max_position_pct": max(0, min(100, max_pos)),
            "stop_loss_pct": 1.5 if asset_class == "futures" else 2.5,
            "max_holding_days": 5 if asset_class == "futures" else 20,
            "leverage_limit": 3 if asset_class == "futures" else 1,
            "blackout_windows": ["交割周", "FOMC", "非农"],
        }

    def _evidence(self, regime: Dict[str, Any], struct: Dict[str, Any],
                  liquidity: Dict[str, Any], rows: List[Dict[str, Any]],
                  notes: Optional[Sequence[str]] = None) -> str:
        extra = "；".join(n for n in (notes or []) if n)
        if self.llm:  # 只在显式注入时用模型润色文字
            try:
                text = str(self.llm(self._evidence_prompt(regime, struct, liquidity, rows)))[:400]
                return f"{text}（{extra}）" if extra else text
            except Exception:  # noqa: BLE001
                pass
        worst = ", ".join(f"{r['name']}={r['signal']}" for r in rows[:5]) or "无指数数据"
        base = (f"波动分位 {regime['vol_level']:.0%}, 混沌分 {regime['choppy']:.2f}, "
                f"结构 chaos {struct['chaos']:.2f}, 流动性 {liquidity['state']}, "
                f"指数：{worst}")
        return f"{base}；{extra}" if extra else base

    @staticmethod
    def _evidence_prompt(regime, struct, liquidity, rows) -> str:
        return (f"用一句话归纳：regime={regime['state']}，结构={struct['corr_state']}，"
                f"流动性={liquidity['state']}，指数={[r['signal'] for r in rows]}。只输出这句话。")

    def _reason(self, action: str, score: float, veto: bool, regime: Dict[str, Any],
                liquidity: Dict[str, Any], struct: Dict[str, Any]) -> str:
        if self.llm:
            try:
                return str(self.llm(
                    f"用一句话说明为什么给 {action}：risk_score={score:.0f}, "
                    f"regime={regime['state']}, 流动性={liquidity['state']}, "
                    f"结构chaos={struct['chaos']}。只输出这句话。"))[:300]
            except Exception:  # noqa: BLE001
                pass
        if veto:
            return f"触发硬否决（{regime['state']}/{liquidity['state']}），只能空仓或强制减仓"
        return (f"{regime['state']} 状态下风险分 {score:.0f}，"
                f"流动性 {liquidity['state']}、结构 chaos {struct['chaos']:.2f} → {action}")


def _safe_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _sig_name(level: int) -> str:
    """信号档位编号 → 名字（与 SIGNAL_ORDER 互逆）。"""
    for name, value in SIGNAL_ORDER.items():
        if value == level:
            return name
    return "normal"


def coerce_brief(value: Any) -> str:
    """把上游传来的"brief"变成字符串。

    流水线里 `${steps.risk.result}` 往往是 hub 回执 dict（`{"brief": "..."}`），
    审计官必须能吃下这种形态，否则 `parse_brief` 会拿到 dict 直接报错。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("brief", "text", "markdown", "md", "content", "result"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return v
        path = value.get("path")
        if isinstance(path, str) and path:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    return fh.read()
            except OSError:
                return ""
        return ""
    return "" if value is None else str(value)


# ═══════════════════════════════════════════ 协议：渲染 / 解析
def render_brief(f: Dict[str, Any]) -> str:
    L: List[str] = ["=== RISK_BRIEF v2.0 ===",
                    f"sender: {f.get('sender', 'risk_manager')}",
                    f"recipient: {f.get('recipient', 'auditor')}",
                    f"asset_class: {f.get('asset_class', 'equity')}",
                    f"timestamp: {f.get('timestamp')}", ""]

    r = f.get("regime") or {}
    L += ["[REGIME]",
          f"state: {r.get('state', 'unknown')}",
          f"choppy_score: {r.get('choppy_score', 0)}",
          f'evidence: "{r.get("evidence", "")}"', ""]

    L += ["[MARKET_RISK_INDEX]  (五大关键指数，股票侧必填)", "indices:"]
    for row in f.get("indices") or []:
        L += [f"  - name: {row.get('name')} | code: {row.get('code')}",
              f"    signal: {row.get('signal')}",
              f'    metric: "{row.get("metric", "")}"']
    L += [f"aggregate_signal: {f.get('aggregate_signal', 'normal')}",
          f"market_breadth: {_fmt(_safe_float(f.get('market_breadth')))}",
          f"sector_rotation_speed: {_fmt(_safe_float(f.get('sector_rotation_speed')), 1, 'd')}",
          ""]

    liq = f.get("liquidity") or {}
    fx = liq.get("futures") or {}
    L += ["[LIQUIDITY_RISK]  (期货侧核心，股票侧也填但权重低)", "market_liquidity:",
          f"  avg_daily_volume: {_fmt(_safe_float(liq.get('avg_daily_volume')), 0)}",
          f"  bid_ask_spread_bps: {_fmt(_safe_float(liq.get('bid_ask_spread_bps')), 1)}",
          f"  slippage_1pct_order: {_fmt(_safe_float(liq.get('slippage_1pct_order')), 2)}",
          f"  exit_time_estimate_hours: {_fmt(_safe_float(liq.get('exit_time_estimate_hours')), 1)}",
          f"liquidity_state: {liq.get('state', 'sufficient')}",
          "futures_specific:",
          f"  open_interest_change_1d: {_fmt(_safe_float(fx.get('oi_change_1d')), 3)}",
          f"  open_interest_change_5d: {_fmt(_safe_float(fx.get('oi_change_5d')), 3)}",
          f"  oi_price_divergence: {str(bool(fx.get('oi_price_divergence'))).lower()}",
          f'  basis_risk: "{fx.get("basis_risk") or "normal"}"',
          f"  delivery_proximity: {_fmt(_safe_float(fx.get('delivery_proximity')), 0)}",
          f"  margin_ratio_current: {_fmt(_safe_float(fx.get('margin_ratio_current')), 2)}",
          f"  margin_call_distance: {_fmt(_safe_float(fx.get('margin_call_distance')), 2)}",
          ""]

    st = f.get("structure") or {}
    L += ["[STRUCTURE_RISK]  (板块/品种结构混沌)",
          f"sector_correlation_matrix_state: {st.get('corr_state', 'stable')}",
          f"leadership_clarity: {st.get('leadership', 'clear')}",
          f"pairs_tradeability: {st.get('pairs', 'high')}",
          f"mean_reversion_state: {st.get('mean_reversion', 'working')}",
          f"structure_chaos_score: {st.get('chaos', 0)}",
          f'structure_evidence: "{st.get("note") or ""}"', ""]

    pc = f.get("position_constraints") or {}
    L += ["[POSITION_CONSTRAINTS]",
          f"max_position_pct: {pc.get('max_position_pct', 0)}",
          f"stop_loss_pct: {pc.get('stop_loss_pct', 2.5)}",
          f"max_holding_days: {pc.get('max_holding_days', 20)}",
          f"leverage_limit: {pc.get('leverage_limit', 1)}",
          f"blackout_windows: {pc.get('blackout_windows') or []}", ""]

    v = f.get("veto") or {}
    L += ["[HARD_VETO]",
          f"veto_triggered: {str(bool(v.get('triggered'))).lower()}",
          f'veto_reason: "{v.get("reason") or ""}"',
          "veto_conditions:"]
    L += [f"  - {rule}" for rule in VETO_RULES]
    L += [""]

    s = f.get("summary") or {}
    L += ["[SUMMARY]",
          f"risk_score: {s.get('risk_score', 0)}",
          f"recommended_action: {s.get('action', 'flat_only')}",
          f'reason: "{s.get("reason", "")}"',
          "=== END RISK_BRIEF ==="]
    return "\n".join(L) + "\n"


def _section_text(text: str, name: str) -> str:
    m = re.search(rf"\[{name}\][^\n]*\n(.*?)(?=\n\[[A-Z_]+\]|\n=== END)", text, re.S)
    return m.group(1) if m else ""


def _kv(block: str, key: str) -> Optional[str]:
    m = re.search(rf"^\s*{re.escape(key)}:\s*(.+)$", block, re.M)
    return m.group(1).strip().strip('"') if m else None


def parse_brief(text: str) -> Dict[str, Any]:
    """把 RISK_BRIEF 文本解析成结构化 dict（供审计师复算，不依赖 LLM）。"""
    out: Dict[str, Any] = {"_raw": text}
    out["asset_class"] = _kv(text, "asset_class")
    out["timestamp"] = _kv(text, "timestamp")

    regime = _section_text(text, "REGIME")
    out["regime"] = {"state": _kv(regime, "state") or "unknown",
                     "choppy_score": _safe_float(_kv(regime, "choppy_score")),
                     "evidence": _kv(regime, "evidence")}

    body = _section_text(text, "MARKET_RISK_INDEX")
    rows: List[Dict[str, Any]] = []
    current: Dict[str, Any] = {}
    for line in body.splitlines():
        s = line.strip()
        m = re.match(r"^-\s*name:\s*(.+?)(?:\s*\|\s*code:\s*(.+))?$", s)
        if m:
            if current:
                rows.append(current)
            current = {"name": m.group(1).strip(), "code": (m.group(2) or "").strip()}
            continue
        if s.startswith("signal:"):
            current["signal"] = s.split(":", 1)[1].strip()
        elif s.startswith("metric:"):
            current["metric"] = s.split(":", 1)[1].strip().strip('"')
    if current:
        rows.append(current)
    out["indices"] = rows
    out["aggregate_signal"] = _kv(body, "aggregate_signal") or "normal"
    out["danger_count"] = sum(1 for r in rows if SIGNAL_ORDER.get(r.get("signal"), 0) >= 2)
    out["market_breadth"] = _safe_float(_kv(body, "market_breadth"))
    out["sector_rotation_speed"] = _safe_float(_kv(body, "sector_rotation_speed", ))

    liq = _section_text(text, "LIQUIDITY_RISK")
    out["liquidity"] = {
        "state": _kv(liq, "liquidity_state"),
        "avg_daily_volume": _safe_float(_kv(liq, "avg_daily_volume")),
        "spread_bps": _safe_float(_kv(liq, "bid_ask_spread_bps")),
        "exit_hours": _safe_float(_kv(liq, "exit_time_estimate_hours")),
        "oi_change_1d": _safe_float(_kv(liq, "open_interest_change_1d")),
        "oi_change_5d": _safe_float(_kv(liq, "open_interest_change_5d")),
        "oi_price_divergence": (_kv(liq, "oi_price_divergence") or "false") == "true",
        "basis_risk": _kv(liq, "basis_risk"),
        "delivery_days": _safe_float(_kv(liq, "delivery_proximity")),
        "margin_ratio": _safe_float(_kv(liq, "margin_ratio_current")),
        "margin_call_distance": _safe_float(_kv(liq, "margin_call_distance")),
    }

    st = _section_text(text, "STRUCTURE_RISK")
    out["structure"] = {
        "corr_state": _kv(st, "sector_correlation_matrix_state"),
        "leadership": _kv(st, "leadership_clarity"),
        "pairs": _kv(st, "pairs_tradeability"),
        "mean_reversion": _kv(st, "mean_reversion_state"),
        "chaos": _safe_float(_kv(st, "structure_chaos_score")),
    }

    v = _section_text(text, "HARD_VETO")
    out["veto"] = {"triggered": (_kv(v, "veto_triggered") or "false") == "true",
                   "reason": _kv(v, "veto_reason")}

    s = _section_text(text, "SUMMARY")
    out["summary"] = {"risk_score": _safe_float(_kv(s, "risk_score")),
                      "action": _kv(s, "recommended_action"),
                      "reason": _kv(s, "reason")}
    out["vol_pct"] = _parse_metric_vol(rows)
    out["drawdown"] = _parse_metric_dd(rows)
    return out


def _parse_metric_vol(rows: List[Dict[str, Any]]) -> Optional[float]:
    for r in rows:
        m = re.search(r"vol=(\d+)%ile", r.get("metric") or "")
        if m:
            return float(m.group(1)) / 100
    return None


def _parse_metric_dd(rows: List[Dict[str, Any]]) -> Optional[float]:
    for r in rows:
        m = re.search(r"dd=(-?\d+(?:\.\d+)?)%", r.get("metric") or "")
        if m:
            return float(m.group(1)) / 100
    return None


# ═══════════════════════════════════════════ 审计师
class Auditor:
    """接收 `RISK_BRIEF` 字符串，输出 `AUDIT_VERDICT v2.0`。

    只做三件事，不改风控官的任何数字：
    1. **复算**：波动率分位、最大回撤、流动性退出时间，与 brief 里的值对比；
    2. **一致性**：regime vs 模型类型、指数信号 vs 提案仓位、veto vs 建议动作；
    3. **查漏报**：指数 danger 数够了但 aggregate 没升级、硬否决满足但 `veto_triggered=false`。

    `llm` 只用于 REASON 的文字组织（可选、默认关闭），所有判定都不经过它。
    """

    def __init__(self, llm: Optional[Callable[[str], str]] = None,
                 vol_tolerance: float = 0.15, dd_tolerance: float = 0.03) -> None:
        self.llm = llm
        self.vol_tolerance = vol_tolerance
        self.dd_tolerance = dd_tolerance

    # ---------------- 入口 ----------------
    def review(self, risk_brief: Any, modeler_output: Optional[Dict[str, Any]] = None,
               data: Optional[Dict[str, Any]] = None) -> str:
        return render_verdict(self.audit(coerce_brief(risk_brief), modeler_output or {},
                                         data or {}))

    def audit(self, risk_brief: str, modeler: Dict[str, Any],
              data: Dict[str, Any]) -> Dict[str, Any]:
        brief = coerce_brief(risk_brief)
        if not brief.strip():
            raise ValueError("RISK_BRIEF 为空：没有可复核的内容，不能产出 AUDIT_VERDICT")
        b = parse_brief(brief)
        model = str(modeler.get("model") or "trend")
        side = str(modeler.get("side") or "long")
        positions = int(modeler.get("positions") or 1)
        action = str(b["summary"].get("action") or "flat_only")
        full = ACTION_ORDER.get(action, 0) <= 0
        danger = int(b.get("danger_count") or 0)
        regime = str(b["regime"].get("state") or "unknown")
        aggregate = str(b.get("aggregate_signal") or "normal")
        liq, st = b["liquidity"], b["structure"]
        veto_on = bool(b["veto"].get("triggered"))

        # 1) 复算（同一份数据、纯数值，不调模型）
        recheck = [
            self._cmp("volatility_20d", b.get("vol_pct"), self._recompute_vol(data),
                      self.vol_tolerance),
            self._cmp("max_drawdown", b.get("drawdown"), self._recompute_dd(data),
                      self.dd_tolerance),
            self._cmp("liquidity_exit", liq.get("exit_hours"),
                      _safe_float((data.get("market") or {}).get("exit_hours")), 0.5,
                      ratio=True),
        ]
        if (liq.get("oi_change_5d") or 0) < 0 and not liq.get("oi_price_divergence"):
            ret5 = _safe_float((data.get("market") or {}).get("ret_5d")) or 0
            if ret5 > 0:
                recheck.append({"metric": "oi_price_divergence", "reported": False,
                                "recomputed": True, "result": "mismatch"})
        mismatches = [r for r in recheck if r["result"] == "mismatch"]

        # 2) 一致性
        consistency: List[str] = []
        if model in ("trend", "trend_following") and regime in ("choppy", "unknown"):
            consistency.append(f"regime={regime} 而模型是趋势跟踪 → 可能失效，应降级")
        if model in ("mean_reversion", "mean_rev") and regime == "trending":
            consistency.append(f"regime={regime} 而模型是均值回归 → 可能失效")
        if danger >= 3 and full:
            consistency.append(f"{danger} 个指数 danger 但提案满仓 → 矛盾")
        if veto_on and full:
            consistency.append("veto_triggered=true 但建议仍是开仓 → 内部矛盾")

        # 3) 漏报
        missing: List[str] = []
        if danger >= 3 and aggregate not in ("danger", "crisis"):
            missing.append(f"指数 danger 数={danger} 但 aggregate={aggregate} → 应升级")
        recalc_veto = self._recompute_veto(b, model, side, positions, action)
        if recalc_veto and not veto_on:
            missing.append("硬否决满足但 veto_triggered=false（漏报）：" + "；".join(recalc_veto))

        # 4) 判定
        reasons_reject = list(missing)
        if veto_on and full:
            reasons_reject.append("内部矛盾：风控官已否决，但建议动作仍是开仓")
        reasons_modify = [r["metric"] + " 与复算不一致" for r in mismatches]
        for c in consistency:
            (reasons_reject if "矛盾" in c and "内部" not in c else reasons_modify).append(c)

        if reasons_reject:
            decision = "REJECT"
        elif reasons_modify:
            decision = "MODIFY"
        else:
            decision = "APPROVE"

        modified = self._modified_action(decision, action, danger, veto_on, model, regime)
        binding = self._binding(risk_brief, decision, modified)
        cross = self._cross_check(b, recheck, regime, st, liq, danger)
        reason = self._reason(decision, reasons_reject, reasons_modify, regime, liq, st)

        return {
            "sender": "auditor", "recipient": "risk_manager (抄送: trader / human)",
            "timestamp": b.get("timestamp"),
            "recheck": recheck,
            "consistency": {
                "regime_vs_model": consistency[0] if consistency else "一致",
                "index_signals_vs_position": (f"{danger} 个 danger vs {action}"
                                              if danger else "无 danger"),
                "details": consistency,
            },
            "cross_check": cross,
            "verdict": {"decision": decision, "modified_action": modified,
                        "binding_conditions": binding, "override_available": True},
            "reason": reason,
            "mismatches": [r["metric"] for r in mismatches],
        }

    # ---------------- 复算 ----------------
    @staticmethod
    def _recompute_vol(data: Dict[str, Any]) -> Optional[float]:
        for item in (data.get("indices") or {}).values():
            v = _vol_pct((item or {}).get("close") or [])
            if v is not None:
                return v
        return None

    @staticmethod
    def _recompute_dd(data: Dict[str, Any]) -> Optional[float]:
        for item in (data.get("indices") or {}).values():
            dd = _max_drawdown((item or {}).get("close") or [])
            if dd is not None:
                return dd
        return None

    @staticmethod
    def _cmp(metric: str, reported: Optional[float], recomputed: Optional[float],
             tol: float, ratio: bool = False) -> Dict[str, Any]:
        if reported is None or recomputed is None:
            return {"metric": metric, "reported": reported, "recomputed": recomputed,
                    "result": "n/a"}
        diff = abs(reported - recomputed)
        ok = (diff <= tol) if not ratio else (recomputed and diff / abs(recomputed) <= tol)
        return {"metric": metric, "reported": round(reported, 4),
                "recomputed": round(recomputed, 4), "diff": round(diff, 4),
                "result": "match" if ok else "mismatch"}

    @staticmethod
    def _recompute_veto(b: Dict[str, Any], model: str, side: str, positions: int,
                        action: str) -> List[str]:
        liq, st = b["liquidity"], b["structure"]
        regime = b["regime"].get("state")
        full = ACTION_ORDER.get(action, 0) <= 0
        out: List[str] = []
        if regime == "panic" and side == "long" and full:
            out.append("panic 且做多/满仓")
        if regime == "choppy" and (st.get("chaos") or 0) > 0.7 and model in ("trend", "trend_following"):
            out.append("choppy + chaos>0.7 + 趋势模型")
        if int(b.get("danger_count") or 0) >= 3 and full:
            out.append("≥3 指数 danger 且满仓")
        if liq.get("state") == "frozen":
            out.append("流动性 frozen")
        gap = liq.get("margin_call_distance")
        if gap is not None and gap < 0.03:
            out.append(f"距追保 {gap:.1%}<3%")
        delivery = liq.get("delivery_days")
        if delivery is not None and delivery < 5 and action in ("add", "full_open", "open"):
            out.append(f"交割 {delivery:.0f} 天<5 且加仓")
        if st.get("corr_state") == "broken" and positions > 1:
            out.append("相关性 broken 且多品种分散")
        if (liq.get("margin_ratio") or 0) > 0.8:
            out.append(f"保证金占用 {liq['margin_ratio']:.0%}>80%")
        return out

    @staticmethod
    def _modified_action(decision: str, action: str, danger: int, veto: bool,
                         model: str, regime: str) -> Optional[str]:
        if decision == "APPROVE":
            return None
        if decision == "REJECT":
            return "flat_only"
        if veto or danger >= 3:
            return "flat_only"
        if action in ("full_open", "open", "add") and (danger >= 2 or regime in ("choppy", "unknown")):
            return "reduce_50"
        return action

    @staticmethod
    def _binding(brief: str, decision: str, modified: Optional[str]) -> List[str]:
        pc = _section_text(brief, "POSITION_CONSTRAINTS")
        max_pos = _safe_float(_kv(pc, "max_position_pct"))
        stop = _safe_float(_kv(pc, "stop_loss_pct"))
        out: List[str] = []
        if max_pos is not None and max_pos < 100:
            out.append(f"仓位不得超过 {max_pos:.0f}%")
        if stop is not None:
            out.append(f"止损必须设在 {stop}%")
        if decision != "APPROVE":
            out.append("仅限开盘 30 分钟内执行")
            out.append("regime 变化后必须重新出 RISK_BRIEF")
        if modified:
            out.append(f"实际执行按 {modified}")
        return out

    def _cross_check(self, b: Dict[str, Any], recheck: List[Dict[str, Any]],
                     regime: str, st: Dict[str, Any], liq: Dict[str, Any],
                     danger: int) -> List[str]:
        out: List[str] = []
        choppy = b["regime"].get("choppy_score")
        rotation = b.get("sector_rotation_speed")
        if choppy is not None and rotation is not None:
            out.append(f"choppy_score={choppy:.2f} ↔ 板块轮动 {rotation:.1f}d → "
                       f"{'确认混沌' if rotation < 5 else '轮动尚可'}")
        if liq.get("oi_change_5d") is not None:
            out.append(f"流动性={liq.get('state')} ↔ OI 5d {liq['oi_change_5d']:+.0%} → "
                       f"{'资金流出' if liq['oi_change_5d'] < 0 else '资金流入'}")
        if st.get("chaos") is not None:
            out.append(f"structure_chaos={st['chaos']:.2f} ↔ 相关性 {st.get('corr_state')} → "
                       f"{'结构失效' if st.get('corr_state') == 'broken' else '结构尚存'}")
        mism = [r["metric"] for r in recheck if r["result"] == "mismatch"]
        if mism:
            out.append(f"复算不一致：{mism}")
        if danger >= 3:
            out.append(f"{danger} 个指数 danger：已要求降仓/空仓")
        return out

    def _reason(self, decision: str, rejects: List[str], modifies: List[str],
                regime: str, liq: Dict[str, Any], st: Dict[str, Any]) -> str:
        if self.llm:
            try:
                return str(self.llm(
                    f"用3-5句说明 {decision} 的理由：regime={regime}, "
                    f"流动性={liq.get('state')}, chaos={st.get('chaos')}, "
                    f"问题={rejects + modifies}。"))[:600]
            except Exception:  # noqa: BLE001
                pass
        parts = [f"判定 {decision}。"]
        if rejects:
            parts.append("必须驳回：" + "；".join(rejects) + "。")
        if modifies:
            parts.append("需要修正：" + "；".join(modifies) + "。")
        if decision == "APPROVE":
            parts.append(f"复算与一致性检查均通过（regime={regime}, "
                         f"流动性={liq.get('state')}, chaos={st.get('chaos')}）。")
        parts.append("风控官的数字未被改写；如需覆盖，请人工签字后重出 RISK_BRIEF。")
        return " ".join(parts)


# ═══════════════════════════════════════════ 审计回执协议
def render_verdict(f: Dict[str, Any]) -> str:
    v = f.get("verdict") or {}
    L: List[str] = ["=== AUDIT_VERDICT v2.0 ===",
                    f"sender: {f.get('sender', 'auditor')}",
                    f"recipient: {f.get('recipient', 'risk_manager')}",
                    f"timestamp: {f.get('timestamp')}", "", "[RECHECK]",
                    "recalculated_metrics:"]
    for r in f.get("recheck") or []:
        L.append(f"  - {r['metric']}: 自算 {r.get('recomputed')} vs 风控官 "
                 f"{r.get('reported')} → {r['result']}")
    L += ["", "[CONSISTENCY]",
          f'regime_vs_model: "{f["consistency"]["regime_vs_model"]}"',
          f'index_signals_vs_position: "{f["consistency"]["index_signals_vs_position"]}"',
          "", "[CROSS_CHECK]"]
    L += [f"- {line}" for line in (f.get("cross_check") or ["（无）"])]
    L += ["", "[VERDICT]",
          f"decision: {v.get('decision', 'REJECT')}"]
    if v.get("modified_action"):
        L.append(f"modified_action: {v['modified_action']}")
    L.append("binding_conditions:")
    L += [f'  - "{c}"' for c in (v.get("binding_conditions") or [])]
    L.append(f"override_available: {str(bool(v.get('override_available', True))).lower()}")
    L += ["", "[REASON]", f.get("reason", ""), "=== END AUDIT_VERDICT ==="]
    return "\n".join(L) + "\n"


def parse_verdict(text: str) -> Dict[str, Any]:
    m = re.search(r"^decision:\s*(\w+)", text or "", re.M)
    mod = re.search(r"^modified_action:\s*(\w+)", text or "", re.M)
    binding = re.findall(r'^\s*-\s*"(.+)"$', text or "", re.M)
    return {"decision": m.group(1) if m else None,
            "modified_action": mod.group(1) if mod else None,
            "binding_conditions": binding}

# ═══════════════════════════════════════════ Hub 接入
def run_action(action: str, params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
               ) -> Dict[str, Any]:
    """动作执行体：纯函数，单测可直调（不经 Hub）。

    · `brief`  风控官出稿   params: {data|market_data, asset_class?, llm?}
    · `review` 审计官复核   params: {brief, modeler?, data?}
    """
    if action == "brief":
        data = params.get("data") or params.get("market_data") or {}
        if not isinstance(data, dict) or not data:
            return {"ok": False, "error": "risk/brief 需要 params.data（indices/market/futures/structure/proposal）"}
        data = dict(data)
        data["asset_class"] = data.get("asset_class") or params.get("asset_class") or "futures"
        llm = params.get("llm") if callable(params.get("llm")) else None
        brief = RiskManager(llm=llm).generate_report(data)
        parsed = parse_brief(brief)
        return {"ok": True, "brief": brief,
                "risk_score": parsed["summary"].get("risk_score"),
                "action": parsed["summary"].get("action"),
                "veto": parsed["veto"].get("triggered"),
                "regime": parsed["regime"].get("state")}
    if action == "review":
        llm = params.get("llm") if callable(params.get("llm")) else None
        verdict = Auditor(llm=llm).review(params.get("brief"), params.get("modeler") or {},
                                          params.get("data") or {})
        return {"ok": True, "verdict": verdict, **parse_verdict(verdict)}
    raise ValueError(f"风控官不支持的动作：{action}")


def register(runtime, capability: str = "risk", actions: Sequence[str] = RISK_ACTIONS,
             **kwargs: Any) -> None:
    """把一个 Agent 注册成风控官（capability=risk）。

    ```python
    from multi_agent.integrations.risk import register
    register(runtime)          # 动作：brief
    ```

    审计官那侧不在这里注册：它由 `integrations.audit.register()` 提供
    `auditor:review_brief`，两边通过 RISK_BRIEF / AUDIT_VERDICT 文本通信。
    """
    for action in actions:
        runtime.add_handler(capability, action,
                            (lambda a: (lambda params, ctx: run_action(a, params, ctx)))(action))


# ============================================================
# 股票专用风控官（stock_risk_manager）
# ------------------------------------------------------------
# 为什么再开一个：通用 RiskManager 同时管股票 / 期货 / 债券，口径必须兼容三边，
# 于是它对「全市场风险偏好」只能给出通用结论。股票交易需要的是一条**只属于 A 股**的
# 闸门：全市场风控评分（情绪/估值/广度）+ 总分档位 → 总仓位上限 + 红灯否决。
# 这个角色绑定「全市场风控评分」技能，输入取它的**文字版**（每个因子算出多少、
# 证据、缺口），而不是自己另算一套指标；期货/债券继续走通用 risk_manager。
# ============================================================

#: 股票专用风控官适用的资产类别（其余一律不适用，交回通用风控官）
STOCK_ASSET_CLASSES = ("equity", "stock", "a_share", "ashare", "股票")

#: 总分档位 → (档位名, 仓位上限 %, RISK_BRIEF regime, recommended_action)
STOCK_CAP_BANDS: Tuple[Tuple[float, str, int, str, str], ...] = (
    (75.0, "低风险", 80, "normal", "full_open"),
    (60.0, "中低风险", 60, "normal", "open"),
    (45.0, "中性", 40, "warning", "reduce_30"),
    (0.0, "高风险", 20, "danger", "flat_only"),
)

#: 红灯命中时的仓位上限（一票否决口径，与风控评分技能一致）
STOCK_RED_FLAG_CAP = 20


class NotApplicableError(ValueError):
    """非股票资产类别调用股票专用风控官时抛这个，让调用方交回通用风控官。"""


def _parse_stock_text(text: str) -> Dict[str, Any]:
    """从风控评分文字版里兜底解析总分/档位/仓位上限（结构化字段缺失时用）。"""
    out: Dict[str, Any] = {}
    m = re.search(r"总分\s*([0-9.]+)\s*/\s*100", text)
    if m:
        out["score"] = float(m.group(1))
    m = re.search(r"档位：(\S+?)\s+全市场总仓位上限\s*(\d+)%", text)
    if m:
        out["grade"] = m.group(1)
        out["position_cap"] = int(m.group(2))
    m = re.search(r"红灯检查：(\d+)\s*/\s*(\d+)\s*命中", text)
    if m:
        out["red_flag_hit"] = int(m.group(1)) > 0
    return out


def stock_band(score: Optional[float]) -> Dict[str, Any]:
    """总分 → 档位 / 仓位上限 / regime / 动作。分数缺失返回不可执行档。"""
    v = _safe_float(score)
    if v is None:
        return {"grade": None, "cap": 0, "regime": "danger", "action": "flat_only"}
    for floor, grade, cap, regime, action in STOCK_CAP_BANDS:
        if v >= floor:
            return {"grade": grade, "cap": cap, "regime": regime, "action": action}
    return {"grade": "高风险", "cap": 20, "regime": "danger", "action": "flat_only"}


class StockRiskManager:
    """股票专用风控官：全市场风控评分（文字版输入）→ 仓位上限 + 红灯否决。

    与通用 :class:`RiskManager` 的关系：**并存，不替代**。通用风控官继续管
    股票/期货/债券的通用项（指数信号、流动性、结构、保证金）；本角色只管
    股票交易里那一层「全市场风险偏好 → 总仓位天花板」。

    数据契约（`generate_report(data)`）::

        {
          "asset_class": "equity",             # 必需；非股票会被拒（NotApplicableError）
          "as_of": "2026-11-30",
          "risk_text": "<风控评分文字版原文>",   # 必需（或放在 risk_score.text）
          "risk_score": {"score": 49.1, "grade": "高风险", "position_cap": 20,
                          "red_flag_hit": true, "missing": [...],
                          "weight_scale": 1.0753},   # 可选，缺字段从 text 兜底解析
          "index_vix": {"沪深300": 21.3, ...}    # 可选，用于指数分档
        }

    纪律：
    - 文字版**逐字保留**在 `[MARKET_RISK_SCORE]` 段，审计/人工可直接核对；
    - 评分没取到（`status=not_run` / text 为空）→ 否决，仓位上限 0，**不许默认满仓**；
    - 红灯命中 → 否决，仓位上限压到 20%，原提案降级为观察。
    """

    role = "stock_risk_manager"
    asset_class = "equity"

    def __init__(self, llm: Optional[Callable[[str], str]] = None) -> None:
        self.llm = llm          # 只用于 reason 归纳，默认关闭（零 token）

    # ---------------- 适用范围 ----------------
    @staticmethod
    def applicable(data: Dict[str, Any]) -> bool:
        return str((data or {}).get("asset_class") or "equity").strip().lower() in STOCK_ASSET_CLASSES

    # ---------------- 主入口 ----------------
    def generate_report(self, data: Dict[str, Any]) -> str:
        return render_stock_brief(self.analyze(data or {}))

    def analyze(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if not self.applicable(data):
            raise NotApplicableError(
                f"股票专用风控官只覆盖股票（收到 asset_class={data.get('asset_class')!r}）；"
                "期货/债券请走通用 risk_manager")

        raw = data.get("risk_score") if isinstance(data.get("risk_score"), dict) else {}
        text = str(data.get("risk_text") or data.get("text") or raw.get("text") or "").strip()
        parsed = _parse_stock_text(text) if text else {}

        # 字段可以放在 risk_score 子字典里，也可以直接平铺在 data 上（流水线两种都见过）
        score = _safe_float(raw.get("score"))
        if score is None:
            score = _safe_float(data.get("score"))
        if score is None:
            score = _safe_float(parsed.get("score"))
        red_flag = raw.get("red_flag_hit")
        if red_flag is None:
            red_flag = data.get("red_flag_hit")
        if red_flag is None:
            red_flag = parsed.get("red_flag_hit")
        missing = raw.get("missing") if isinstance(raw.get("missing"), list) else data.get("missing")
        if not isinstance(missing, list):
            missing = []
        weight_scale = _safe_float(raw.get("weight_scale"))
        if weight_scale is None:
            weight_scale = _safe_float(data.get("weight_scale"))

        band = stock_band(score)
        cap = int(band["cap"])
        given_cap = _safe_float(raw.get("position_cap"))
        if given_cap is None:
            given_cap = _safe_float(data.get("position_cap"))
        if band["grade"] is None and given_cap is not None:
            cap = int(given_cap or 0)

        notes: List[str] = []
        not_run = not text and score is None
        if not_run:
            notes.append("风控评分未执行（无文字版、无总分）→ 仓位闸门不可用，按不放行处理")
        if red_flag:
            cap = min(cap, STOCK_RED_FLAG_CAP)
            notes.append("风控评分红灯命中 → 一票否决，仓位上限压到 20%")
        if weight_scale and abs(weight_scale - 1.0) > 1e-9:
            notes.append(f"评分有缺失项，权重按比例分摊（×{weight_scale:.4f}），总分口径为可评归一")
        if missing:
            notes.append("证据缺口：" + "、".join(str(m) for m in missing))

        veto = bool(not_run or red_flag)
        action = "flat_only" if veto else str(band["action"])
        reason = self._reason(band, cap, score, veto, not_run, bool(red_flag))

        idx_rows: List[Dict[str, Any]] = []
        for name, vix in (data.get("index_vix") or {}).items():
            v = _safe_float(vix)
            if v is None:
                continue
            sig = "danger" if v >= 40 else "warning" if v >= 30 else "normal"
            idx_rows.append({"name": str(name), "code": "",
                             "signal": sig, "metric": f"VIX {v:.1f}",
                             "score": 0})

        return {
            "sender": self.role, "recipient": "auditor",
            "asset_class": "equity",
            "timestamp": str(data.get("as_of") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
            "scope": {"applies_to": "equity_only",
                      "note": "股票专用：全市场风控评分 → 总仓位上限；期货/债券走 risk_manager"},
            "regime": {"state": band["regime"],
                       "choppy_score": round(max(0.0, 1.0 - (score if score is not None else 0.0) / 100.0), 2),
                       "evidence": f"风控评分 {score if score is not None else 'NA'}（{band['grade'] or '未执行'}）"},
            "indices": idx_rows,
            "aggregate_signal": band["regime"],
            "market_breadth": None,
            "sector_rotation_speed": None,
            "liquidity": {"state": "not_assessed",
                          "note": "股票专用风控不评估期货流动性/保证金，由通用 risk_manager 负责"},
            "structure": {"corr_state": "not_assessed", "leadership": "not_assessed",
                          "pairs": "not_assessed", "mean_reversion": "not_assessed",
                          "chaos": 0,
                          "note": "股票专用风控不评估结构混沌，由通用 risk_manager 负责"},
            "position_constraints": {"max_position_pct": cap, "stop_loss_pct": 2.5,
                                     "max_holding_days": 20, "leverage_limit": 1,
                                     "blackout_windows": []},
            "veto": {"triggered": veto,
                     "reason": (notes[0] if veto and notes else "")},
            "summary": {"risk_score": int(round(score)) if score is not None else 0,
                        "action": action, "reason": reason},
            "stock_risk": {"score": score, "grade": band["grade"], "cap": cap,
                           "red_flag_hit": bool(red_flag), "missing": missing,
                           "weight_scale": weight_scale, "text": text},
            "data_notes": notes,
        }

    @staticmethod
    def _reason(band: Dict[str, Any], cap: int, score: Optional[float],
                veto: bool, not_run: bool, red_flag: bool) -> str:
        if not_run:
            return "风控评分未执行：无文字版与总分，仓位闸门不可用，按不放行（上限 0%）"
        if red_flag:
            return f"红灯一票否决：风控评分 {score}（{band['grade']}），仓位上限压到 {cap}%"
        return f"风控评分 {score}（{band['grade']}）→ 全市场总仓位上限 {cap}%"


def render_stock_brief(f: Dict[str, Any]) -> str:
    """渲染股票专用风控官的 RISK_BRIEF（保持 v2.0 骨架，外加 [SCOPE]/[MARKET_RISK_SCORE]）。"""
    L: List[str] = ["=== RISK_BRIEF v2.0 ===",
                    f"sender: {f.get('sender', 'stock_risk_manager')}",
                    f"recipient: {f.get('recipient', 'auditor')}",
                    f"asset_class: {f.get('asset_class', 'equity')}",
                    f"timestamp: {f.get('timestamp')}", ""]

    sc = f.get("scope") or {}
    L += ["[SCOPE]",
          f"applies_to: {sc.get('applies_to', 'equity_only')}",
          f'note: "{sc.get("note", "")}"', ""]

    r = f.get("regime") or {}
    L += ["[REGIME]",
          f"state: {r.get('state', 'unknown')}",
          f"choppy_score: {r.get('choppy_score', 0)}",
          f'evidence: "{r.get("evidence", "")}"', ""]

    L += ["[MARKET_RISK_INDEX]  (股票侧指数分档，可选)", "indices:"]
    for row in f.get("indices") or []:
        L += [f"  - name: {row.get('name')} | code: {row.get('code')}",
              f"    signal: {row.get('signal')}",
              f'    metric: "{row.get("metric", "")}"']
    L += [f"aggregate_signal: {f.get('aggregate_signal', 'normal')}", ""]

    sr = f.get("stock_risk") or {}
    L += ["[MARKET_RISK_SCORE]  (全市场风控评分·文字版原文，逐字保留)",
          f"score: {sr.get('score') if sr.get('score') is not None else 'NA'}",
          f"grade: {sr.get('grade') or '未执行'}",
          f"position_cap: {sr.get('cap', 0)}",
          f"red_flag_hit: {str(bool(sr.get('red_flag_hit'))).lower()}",
          f"weight_scale: {sr.get('weight_scale') if sr.get('weight_scale') is not None else 'NA'}",
          f"missing: {', '.join(str(x) for x in (sr.get('missing') or [])) or '-'}",
          "text: |"]
    body = str(sr.get("text") or "").splitlines() or ["（未取到文字版：风控评分未执行）"]
    L += ["  " + line for line in body]
    L += [""]

    pc = f.get("position_constraints") or {}
    L += ["[POSITION_CONSTRAINTS]",
          f"max_position_pct: {pc.get('max_position_pct', 0)}",
          f"stop_loss_pct: {pc.get('stop_loss_pct', 2.5)}",
          f"max_holding_days: {pc.get('max_holding_days', 20)}",
          f"leverage_limit: {pc.get('leverage_limit', 1)}",
          f"blackout_windows: {pc.get('blackout_windows') or []}", ""]

    v = f.get("veto") or {}
    L += ["[HARD_VETO]",
          f"veto_triggered: {str(bool(v.get('triggered'))).lower()}",
          f'veto_reason: "{v.get("reason") or ""}"',
          "veto_conditions:",
          "  - 风控评分未执行（无文字版/无总分）→ 不放行",
          "  - 风控评分红灯命中（融资单周去杠杆 / 沪深300 PE 分位>80% / MA60 线下>70%）",
          ""]

    s = f.get("summary") or {}
    L += ["[SUMMARY]",
          f"risk_score: {s.get('risk_score', 0)}",
          f"recommended_action: {s.get('action', 'flat_only')}",
          f'reason: "{s.get("reason", "")}"',
          "=== END RISK_BRIEF ==="]
    return "\n".join(L) + "\n"


def run_stock_action(action: str, params: Dict[str, Any],
                     ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """股票专用风控官的动作入口（当前只有 `brief`）。"""
    params = dict(params or {})
    if action != "brief":
        raise ValueError(f"股票风控官不支持的动作：{action}")

    data = params.get("data") or params.get("risk_score") or {}
    if isinstance(data, str):
        data = {"risk_text": data}
    if not isinstance(data, dict) or not data:
        return {"ok": False, "error": "stock_risk/brief 需要 params.data（risk_text 或 risk_score）"}
    data = dict(data)
    data["asset_class"] = data.get("asset_class") or params.get("asset_class") or "equity"
    if params.get("risk_text") and not data.get("risk_text"):
        data["risk_text"] = params.get("risk_text")
    if isinstance(params.get("risk_score"), dict) and not data.get("risk_score"):
        data["risk_score"] = params.get("risk_score")
    if params.get("as_of") and not data.get("as_of"):
        data["as_of"] = params.get("as_of")

    # 没拿到评分时自己取（零 token）：data/market_risk 走 DataHub 官方两个接口
    # （market_risk_score 数字 + market_risk_text 文字版）。取数失败不抛异常——
    # 空结果落到下面的 not_run 分支，明确否决；不让取数故障把下游审计级联跳过。
    has_text = bool(str(data.get("risk_text") or data.get("text") or "").strip())
    has_score = isinstance(data.get("risk_score"), dict) and bool(data["risk_score"])
    if not has_text and not has_score:
        from .data_feed import market_risk as fetch_market_risk
        fetched = fetch_market_risk({"as_of": params.get("as_of") or data.get("as_of"),
                                     "datahub_path": params.get("datahub_path"),
                                     "overrides": params.get("overrides")})
        if isinstance(fetched, dict) and fetched:
            fetched = dict(fetched)
            fetched["asset_class"] = data.get("asset_class")
            data = fetched

    try:
        fields = StockRiskManager().analyze(data)
    except NotApplicableError as exc:
        return {"ok": False, "not_applicable": True, "error": str(exc),
                "use_role": "risk_manager"}
    brief = render_stock_brief(fields)
    parsed = parse_brief(brief)
    return {"ok": True, "brief": brief,
            "risk_score": parsed["summary"].get("risk_score"),
            "action": parsed["summary"].get("action"),
            "veto": parsed["veto"].get("triggered"),
            "position_cap": (fields.get("position_constraints") or {}).get("max_position_pct"),
            "grade": (fields.get("stock_risk") or {}).get("grade")}


def register_stock(runtime, capability: str = "stock_risk",
                   actions: Sequence[str] = ("brief",), **kwargs: Any) -> None:
    """把股票专用风控官注册成一个独立 capability（默认 `stock_risk`）。

    只应在股票交易项目里调用（`projects/stock_matt.py`）；期货/债券项目继续用
    `register()` 提供的通用 `risk`。两个风控官并存，互不覆盖。
    """
    for action in actions:
        runtime.add_handler(capability, action,
                            (lambda a: (lambda params, ctx: run_stock_action(a, params, ctx)))(action))
