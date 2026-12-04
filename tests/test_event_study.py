"""事件研究器单元测试：窗口口径、篮子超额、缺失处理、分位、因子分解。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.frameworks.event_study import EventStudy  # noqa: E402

# 事件日 2026-11-11；价格按交易日给（跳过周末），便于核对偏移
DAYS = ["2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11",
        "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17"]


def _series(start: float, steps):
    out, px = [], start
    for d, chg in zip(DAYS, steps):
        px = px * (1 + chg)
        out.append([d, round(px, 4)])
    return out


def _prices():
    return {
        "AAA": _series(100, [0, 0.01, 0.01, -0.082, -0.02, 0.01, 0.02, 0.01]),
        "BBB": _series(100, [0, 0.01, 0.01, -0.03, -0.01, 0.01, 0.01, 0.01]),
        "SPY": _series(100, [0, 0.005, 0.005, 0.002, 0.001, 0.0, 0.001, 0.001]),
    }


def test_window_return_and_excess():
    es = EventStudy(_prices(), benchmark="SPY")
    out = es.run("2026-11-11", {"跌得多": ["AAA"], "跌得少": ["BBB"]})
    assert out["ok"]
    idx = {b["name"]: b for b in out["baskets"]}
    # t0 = 事件日 + 0，基准是事件前一日（11-10）收盘
    assert idx["跌得多"]["returns"]["t0"] < 0
    # 超额：跌得多的 t0 应比基准更负
    assert idx["跌得多"]["excess"]["t0"] < idx["跌得少"]["excess"]["t0"]
    assert out["benchmark"]["symbol"] == "SPY"


def test_missing_symbol_reported_not_faked():
    prices = _prices()
    es = EventStudy(prices, benchmark="SPY")
    out = es.run("2026-11-11", {"混合": ["AAA", "NOT_EXIST"]})
    row = out["baskets"][0]
    assert row["n"] == 1
    assert "NOT_EXIST" in row["missing"]


def test_pctile_needs_enough_history():
    prices = _prices()
    es = EventStudy(prices, benchmark="SPY", history_events=["2026-11-12"])
    out = es.run("2026-11-11", {"跌得多": ["AAA"]})
    assert out["baskets"][0]["pctile"]["t1_t3"] is None      # 样本 1 < 5

    es2 = EventStudy(prices, benchmark="SPY",
                     history_events=["2026-11-09", "2026-11-10", "2026-11-12",
                                     "2026-11-13", "2026-11-16", "2026-11-17"])
    out2 = es2.run("2026-11-11", {"跌得多": ["AAA"]})
    assert 0.0 <= out2["baskets"][0]["pctile"]["t1_t3"] <= 1.0


def test_equal_weight_benchmark_when_no_benchmark():
    es = EventStudy(_prices())
    out = es.run("2026-11-11", {"A": ["AAA"], "B": ["BBB"]})
    assert out["benchmark"]["symbol"] == "equal_weight"
    assert out["benchmark"]["returns"]["t0"] is not None


def test_factor_decomposition_runs():
    factors = {"SPY": _series(100, [0, 0.005, 0.005, 0.002, 0.001, 0.0, 0.001, 0.001]),
               "USD": _series(100, [0, -0.001, -0.001, 0.0, 0.001, 0.0, -0.001, 0.0])}
    es = EventStudy(_prices(), benchmark="SPY", factors=factors)
    out = es.run("2026-11-11", {"跌得多": ["AAA"]}, decompose=True)
    rows = out.get("decompose") or []
    assert rows
    assert "ok" in rows[0]