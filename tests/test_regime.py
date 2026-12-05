"""状态官（frameworks/regime.py）与 panel 注册的单元测试。

钉住四件事：
1. 缺价格 / 缺机制表 → degraded（不猜）；
2. 外部机制没注入外部值 → `unknown`，**不许当「没触发」**；
3. 样本 < 5 不给效果，样本够了才给；
4. 规则本身机械可判：同一份输入跑两遍结果一致（可复算）。
"""
from __future__ import annotations

import copy
import json
from datetime import date, timedelta

from multi_agent.frameworks import regime as regime_mod


def _series(days: int = 400, start: float = 100.0, drift: float = 0.0,
            shock: float = 0.0, shock_at: int = -60) -> list:
    """线性序列 + 可选一次性冲击；日期从 2024-01-01 起按自然日排（周末也有值）。"""
    d0 = date(2024, 1, 1)
    out, px = [], start
    for i in range(days):
        px = px * (1 + drift)
        if i == days + shock_at:
            px = px * (1 + shock)
        out.append({"date": (d0 + timedelta(days=i)).isoformat(), "close": round(px, 4)})
    return out


def _table(rule: dict, symbols=("AAA", "BBB"), kind="price_rule", uid="u1") -> dict:
    return {
        "as_of_universe": {uid: {"label": "测试篮子", "symbols": list(symbols),
                                 "version": "t"}},
        "regimes": [{"id": "r1", "label": "测试机制", "kind": kind, "universe": uid,
                     "rule": rule, "metric": {"window": 10, "benchmark": "self"},
                     "source": "rule:test"}],
    }


PRICES = {"AAA": _series(), "BBB": _series(start=50.0)}
LAST_DAY = (date(2024, 1, 1) + timedelta(days=399)).isoformat()


def test_no_prices_is_degraded():
    out = regime_mod.judge({}, _table({"type": "drawdown_from_high"}), "2025-01-01")
    assert out["ok"] is False and out["degraded"] is True
    assert "价格" in out["reason"]
    assert out["path"] == "rule" and out["llm"] is False


def test_empty_table_is_degraded():
    out = regime_mod.judge(PRICES, {"regimes": []}, "2025-01-01")
    assert out["ok"] is False and out["degraded"] is True
    assert "机制表" in out["reason"]


def test_drawdown_rule_triggered_after_shock():
    deep = {"AAA": _series(shock=-0.20, shock_at=-3),
            "BBB": _series(start=50.0, shock=-0.20, shock_at=-3)}
    thr = {"type": "drawdown_from_high", "lookback": 120, "threshold": -0.12}
    out = regime_mod.judge(deep, _table(thr), LAST_DAY)
    last = out["evaluations"][-1]
    assert last["status"] == "triggered" and last["n"] == 2
    assert last["value"] <= -0.12
    # 冲击之前的那几段应当是 quiet：同一条规则不只在一个方向上成立
    assert any(r["status"] == "quiet" for r in out["evaluations"][:-1])


def test_ma_rule_requires_enough_history():
    rule = {"type": "ma_position_below", "ma": 60, "extra": "ret20_below_zero"}
    short = {"AAA": _series(days=20)}
    out = regime_mod.judge(short, _table(rule, symbols=("AAA",)),
                           (date(2024, 1, 1) + timedelta(days=19)).isoformat())
    row = out["evaluations"][0]
    assert row["status"] == "unknown" and "MA60" in row["detail"]


def test_breadth_rule_counts():
    falling = {"AAA": _series(drift=-0.002), "BBB": _series(start=50.0, drift=-0.002)}
    rule = {"type": "breadth_below", "window": 5, "threshold": 0.34}
    out = regime_mod.judge(falling, _table(rule), LAST_DAY)
    row = out["evaluations"][-1]
    assert row["status"] == "triggered" and row["value"] == 0.0


def test_event_density_uses_calendar():
    rule = {"type": "event_density", "keywords": ["财报", "融资"], "min_count": 2}
    as_of = date.fromisoformat(LAST_DAY)
    evs = [{"date": (as_of - timedelta(days=1)).isoformat(), "event": "英伟达财报"},
           {"date": (as_of - timedelta(days=2)).isoformat(), "event": "云厂商融资发债"}]
    hit = regime_mod.judge(PRICES, _table(rule, kind="event_rule"), LAST_DAY, events=evs)
    assert hit["evaluations"][-1]["status"] == "triggered"
    quiet = regime_mod.judge(PRICES, _table(rule, kind="event_rule"), LAST_DAY)
    assert quiet["evaluations"][-1]["status"] == "quiet"


def test_external_missing_is_unknown_not_quiet():
    rule = {"type": "external_value", "key": "hy_oas_chg_5d",
            "threshold": 0.0, "op": "gt"}
    out = regime_mod.judge(PRICES, _table(rule, kind="external"), "2025-01-01")
    row = out["evaluations"][-1]
    assert row["status"] == "unknown" and "未注入" in row["detail"]
    assert not [r for r in out["evaluations"] if r["status"] == "quiet"]


def test_external_value_injected():
    rule = {"type": "external_value", "key": "hy_oas_chg_5d",
            "threshold": 0.0, "op": "gt"}
    hit = regime_mod.judge(PRICES, _table(rule, kind="external"), "2025-01-01",
                           regime_data={"hy_oas_chg_5d": 12})
    assert hit["evaluations"][-1]["status"] == "triggered"
    bad = regime_mod.judge(PRICES, _table(rule, kind="external"), "2025-01-01",
                           regime_data={"hy_oas_chg_5d": "n/a"})
    assert bad["evaluations"][-1]["status"] == "unknown"


def test_empty_universe_is_insufficient():
    out = regime_mod.judge(PRICES, _table({"type": "drawdown_from_high"}, symbols=()),
                           "2025-01-01")
    row = out["evaluations"][0]
    assert row["status"] == "insufficient" and "篮子" in row["detail"]


def test_effect_needs_five_samples():
    thr = {"type": "drawdown_from_high", "lookback": 120, "threshold": -0.30}
    deep = {"AAA": _series(shock=-0.35, shock_at=-20),
            "BBB": _series(start=50.0, shock=-0.35, shock_at=-20)}
    # 只看 3 天历史 → 同类触发不足 5 次 → 不给效果
    out = regime_mod.judge(deep, _table(thr), LAST_DAY, history_days=3)
    row = out["evaluations"][-1]
    assert row["status"] == "triggered" and row["effect"] is None
    assert any("5" in m for m in out["missing"])
    # 历史够了（25 天）→ 给 trend，对照组缺省 → detrended=None（不补）
    more = regime_mod.judge(deep, _table(thr), LAST_DAY, history_days=25)
    eff = more["evaluations"][-1]["effect"]
    assert eff is not None and eff["n"] >= 5 and eff["detrended"] is None


def test_deterministic_rerun():
    rule = {"type": "ma_position_below", "ma": 60, "extra": "ret20_below_zero"}
    a = regime_mod.judge(PRICES, _table(rule), "2025-01-01", history_days=60)
    b = regime_mod.judge(copy.deepcopy(PRICES), _table(rule), "2025-01-01",
                         history_days=60)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_weeks_are_split_into_consecutive_seven_days():
    as_of = date(2025, 1, 15)
    segs = regime_mod._segments(as_of, 21, "week")
    assert segs[-1]["end"] == as_of.isoformat()
    # 第一段从回看起点截断（周中），之后每段都从周一起、相邻相差 7 天
    for seg in segs[1:]:
        assert date.fromisoformat(seg["start"]).weekday() == 0
    for a, b in zip(segs[1:], segs[2:]):
        assert (date.fromisoformat(b["start"])
                - date.fromisoformat(a["start"])).days == 7
    months = regime_mod._segments(as_of, 90, "month")
    assert months[-1]["end"] == as_of.isoformat()
    assert all(s["start"].endswith("-01") for s in months[1:])


def test_table_file_is_valid_and_draft_safe():
    """默认机制表要能读、每条都要有 id / universe / rule（否则状态官跑不起来）。"""
    doc = regime_mod.load_json(str(regime_mod.DEFAULT_REGIMES))
    assert doc["regimes"], "默认机制表为空"
    for reg in doc["regimes"]:
        assert reg.get("id") and reg.get("universe") and reg.get("rule")
        assert reg["universe"] in doc["as_of_universe"]
        # 外部机制必须写明缺什么（不许静默 unknown）
        if reg.get("kind") == "external":
            assert reg.get("data_note")