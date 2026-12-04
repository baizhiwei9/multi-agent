"""财务日历（EarningsCalendar）单元测试：窗口展开、事实覆盖、视野边界、降级。"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.frameworks.events.earnings import (  # noqa: E402
    EarningsCalendar, from_windows, load_windows)

RULES = [
    {"id": "us_cloud_q4", "market": "US", "label": "云厂商 Q4 财报",
     "symbols": ["MSFT", "GOOGL", "AMZN", "META"],
     "months": [1], "day_from": 20, "day_to": 10,
     "verify": "查公司 IR", "basis": "历史集中在 1 月下旬至 2 月上旬"},
]


def test_window_expands_cross_month():
    """1/20→2/10 应被展开成跨月窗口，并裁到 ahead 范围内。"""
    out = from_windows("2026-12-04", RULES, back=30, ahead=60)
    assert len(out) == 1
    assert out[0]["date"] == "2027-01-20"
    assert out[0]["kind"] == "window"
    assert out[0]["market"] == "US"


def test_window_out_of_horizon_is_dropped():
    """只往后看 30 天时，1/20（47 天后）不该出现——这正是旧日历官扫不到的原因。"""
    assert from_windows("2026-12-04", RULES, back=30, ahead=30) == []


def test_window_without_verify_is_dropped():
    bad = [dict(RULES[0], verify="")]
    assert from_windows("2026-12-04", bad, back=30, ahead=60) == []


def test_fact_and_window_both_kept():
    """数据源给的具体披露日与季节窗口并存：一个事实、一个窗口。"""
    def fetch(market, start, end):
        return [{"obs_date": "2027-01-28", "symbol": "MSFT", "name": "微软",
                 "market": "US", "fiscal_period": "Q4", "source": "nasdaq"}]

    cal = EarningsCalendar(today="2026-12-04", fetch=fetch,
                           windows_path=None, back=30, ahead=60, markets=["us"])
    cal._windows = RULES                       # 绕过文件路径，直接给规则
    out = cal.scan()
    kinds = {e["kind"] for e in out["events"]}
    assert kinds == {"fact", "window"}
    assert out["meta"]["counts"]["fact"] == 1
    assert out["meta"]["degraded"] is False


def test_fetch_failure_degrades_but_keeps_windows():
    def boom(**kwargs):
        raise RuntimeError("源断了")

    cal = EarningsCalendar(today="2026-12-04", fetch=boom,
                           windows_path=None, back=30, ahead=60, markets=["us"])
    cal._windows = RULES
    out = cal.scan()
    assert out["meta"]["degraded"] is True
    assert out["meta"]["errors"]
    assert out["events"] and out["events"][0]["kind"] == "window"


def test_load_windows_reads_repo_config():
    """仓库里的 config/events/earnings_windows.json 必须能被读到且都有 verify。"""
    rows = load_windows("config/events/earnings_windows.json")
    assert rows, "窗口规则为空"
    assert all(str(r.get("verify") or "").strip() for r in rows)