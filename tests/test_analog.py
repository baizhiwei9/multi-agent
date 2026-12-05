"""形态类比官（frameworks/analog.py）的单元测试。

钉住五件事：
1. 数据不够 / 找不到相似段 → 明确说不行，**不硬凑相似、不给概率**；
2. 相似段必须有重叠排除（不能拿自己跟自己比）；
3. 匹配数 < 5 只给计数，概率与胜率一律 None；
4. 事件按类目归并，命中窗口是 (匹配结束日, +forward_days]；
5. 同一输入跑两遍结果一致（可复算）。
"""
from __future__ import annotations

import copy
import json
import math
from datetime import date, timedelta

from multi_agent.frameworks import analog


def _wave(days: int = 600, period: float = 14.0, amp: float = 0.06,
          start: float = 100.0) -> dict:
    """周期波形+缓慢漂移：历史里必然存在与窗口内形态相似的段。"""
    d0 = date(2023, 1, 2)
    rows = []
    px = start
    for i in range(days):
        px = start * (1 + 0.0001 * i) * (1 + amp * math.sin(i / period))
        rows.append({"date": (d0 + timedelta(days=i)).isoformat(),
                     "close": round(px, 4)})
    return {"AAA": rows}


PRICES = _wave()
LAST = PRICES["AAA"][-1]["date"]


def test_no_prices_is_insufficient():
    out = analog.analyze({}, "AAA", LAST)
    assert out["ok"] is False and out["status"] == "insufficient"
    assert out["llm"] is False and out["path"] == "algo"


def test_too_short_is_insufficient():
    short = {"AAA": PRICES["AAA"][:30]}
    out = analog.analyze(short, "AAA", short["AAA"][-1]["date"])
    assert out["ok"] is False and "至少要" in out["reason"]


def test_finds_similar_segments_and_excludes_current_window():
    out = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=6, min_corr=0.7)
    assert out["ok"] is True and out["status"] == "ok"
    matches = out["matches"]
    assert 1 <= len(matches) <= 6
    cur_start = PRICES["AAA"][-40]["date"]
    assert all(m["end"] < cur_start for m in matches)      # 不与自己重叠
    assert all(m["corr"] >= 0.7 for m in matches)
    # 相关降序
    corrs = [m["corr"] for m in matches]
    assert corrs == sorted(corrs, reverse=True)


def test_no_match_does_not_force_probability():
    # 确定性伪随机游走：段与段之间几乎不相关 → 不该硬凑出相似段
    d0 = date(2023, 1, 2)
    state, px, rows = 12345, 100.0, []
    for i in range(600):
        state = (1103515245 * state + 12345) % (2 ** 31)
        px *= 1 + ((state / 2 ** 31) - 0.5) * 0.06
        rows.append({"date": (d0 + timedelta(days=i)).isoformat(),
                     "close": round(px, 4)})
    out = analog.analyze({"AAA": rows}, "AAA", rows[-1]["date"], min_corr=0.98)
    assert out["status"] == "no_match"
    assert out["matches"] == []
    assert "不给事件概率" in out["reason"]


def test_small_sample_gives_counts_only():
    out = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=2, min_corr=0.6)
    assert out["status"] == "ok" and len(out["matches"]) <= 2
    if len(out["matches"]) < 5:
        assert all(s["prob"] is None for s in out["event_stats"])
        assert out["forward"]["win_rate"] is None
        assert any("匹配只有" in m for m in out["missing"])


def test_event_window_and_category():
    out = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=6, min_corr=0.6,
                         forward_days=10)
    assert out["matches"]
    m = out["matches"][0]
    evs = [{"date": m["end_day_plus"], "event": "英伟达财报与指引"},
           {"date": m["end"], "event": "窗口内当天不算"}]
    out2 = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=6, min_corr=0.6,
                          forward_days=10, events=evs)
    hit = out2["matches"][0]["events"]
    assert all(e["date"] > m["end"] for e in hit)          # 开区间，不含结束日
    assert all(e["category"] in ("财报/指引", "其他") for e in hit)
    assert any(s["category"] == "财报/指引" for s in out2["event_stats"])


def test_large_sample_gives_probability():
    out = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=8, min_corr=0.5,
                         forward_days=5)
    if len(out["matches"]) >= analog.MIN_SAMPLE:
        assert out["forward"]["win_rate"] is not None
        for s in out["event_stats"]:
            assert s["prob"] is None or 0 <= s["prob"] <= 1


def test_forward_return_matches_price_ratio():
    out = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=5, min_corr=0.6,
                         forward_days=10)
    closes = {r["date"]: r["close"] for r in PRICES["AAA"]}
    for m in out["matches"]:
        assert abs(m["fwd_ret"] - (closes[m["end_day_plus"]] / closes[m["end"]] - 1)) < 1e-6


def test_deterministic_rerun():
    a = analog.analyze(copy.deepcopy(PRICES), "AAA", LAST, window=40, top_k=5)
    b = analog.analyze(copy.deepcopy(PRICES), "AAA", LAST, window=40, top_k=5)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_min_gap_dedupes_neighbours():
    loose = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=5,
                           min_corr=0.5, min_gap=0)
    strict = analog.analyze(PRICES, "AAA", LAST, window=40, top_k=5,
                            min_corr=0.5, min_gap=20)
    ends = [date.fromisoformat(m["end"]).toordinal() for m in strict["matches"]]
    assert all(abs(a - b) >= 20 for a, b in zip(ends, ends[1:]))
    assert len(strict["matches"]) <= len(loose["matches"])