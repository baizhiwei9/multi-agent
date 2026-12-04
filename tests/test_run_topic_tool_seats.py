"""`run_topic` 与 `run_once` 共用工具席入参（issue #106 待定 5）。

盯三条底线：

1. 两条入口共用 `tool_seat_params` 一套组装口径 —— 各写一份迟早会漂；
2. 文件读不动 / 顶层形状不对**当场退出**（`SystemExit`），不把 debate 跑完
   （花钱、花时间）才发现价格文件路径写错；
3. 没给参数就是 `None`，`run()` 据此把该席标 `skipped`，报告里写原因、不出数。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from examples.detective_panel import run_once
from examples.detective_panel import run_topic

#: run_once 的 CLI 参数名，缺省值按 run_once.py 的 argparse 声明补齐
DEFAULTS = {"prices": None, "baskets": None, "event_day": None,
            "benchmark": None, "history_events": None, "factors": None,
            "decompose": False, "scenarios": None, "scenario_delta": 0.1,
            "scenario_before": None}


def _ns(**kw) -> argparse.Namespace:
    base = dict(DEFAULTS)
    base.update(kw)
    return argparse.Namespace(**base)


def _write(tmp_path: Path, name: str, obj) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_nothing_given_returns_none() -> None:
    """一个参数都不给：两席都是 None，不该凭空造一个空 payload 去跑。"""
    assert run_once.tool_seat_params(_ns()) == {"event_study": None, "scenario": None}


def test_event_study_params_assembled(tmp_path: Path) -> None:
    prices = _write(tmp_path, "prices.json",
                    {"AAA": [{"date": "2026-10-01", "close": 100.0}]})
    baskets = _write(tmp_path, "baskets.json", {"甲篮子": ["AAA"]})
    seat = run_once.tool_seat_params(_ns(
        prices=prices, baskets=baskets, event_day="2026-10-10", benchmark="IDX"))
    es = seat["event_study"]
    assert es["event_day"] == "2026-10-10"
    assert es["benchmark"] == "IDX"
    assert "AAA" in es["prices"]
    assert es["baskets"]["甲篮子"] == ["AAA"]
    assert seat["scenario"] is None


def test_scenario_needs_cases_not_just_delta(tmp_path: Path) -> None:
    """只给 --scenario-delta 不该凑出一个 scenario（没情形就没得合成）。"""
    assert run_once.tool_seat_params(_ns(scenario_delta=0.2))["scenario"] is None
    cases = _write(tmp_path, "scenarios.json", [
        {"id": "A", "label": "甲", "prob": 0.55, "weights": {"读法": 1.0}},
        {"id": "B", "label": "乙", "prob": 0.45, "weights": {"读法": 1.0}},
    ])
    seat = run_once.tool_seat_params(_ns(scenarios=cases, scenario_delta=0.2))
    assert seat["scenario"]["scenarios"]
    assert seat["scenario"]["delta"] == 0.2


def test_unreadable_file_exits_early(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        run_once.tool_seat_params(_ns(prices=str(tmp_path / "nope.json")))


def test_wrong_top_level_shape_exits_early(tmp_path: Path) -> None:
    bad = _write(tmp_path, "bad.json", [1, 2, 3])       # 价格必须是 JSON 对象
    with pytest.raises(SystemExit):
        run_once.tool_seat_params(_ns(prices=bad))


def test_run_topic_accepts_the_same_flags() -> None:
    """run_topic 也认这套参数 —— 否则「同步」只是嘴上说。"""
    args = run_topic.build_parser().parse_args(["一句话议题"])
    for attr in DEFAULTS:
        assert hasattr(args, attr), attr


def test_run_topic_namespace_feeds_the_shared_builder(tmp_path: Path) -> None:
    """run_topic 的 namespace 直接喂同一个组装函数，结果与 run_once 一致。"""
    prices = _write(tmp_path, "prices.json",
                    {"AAA": [{"date": "2026-10-01", "close": 100.0}]})
    args = run_topic.build_parser().parse_args(
        ["一句话议题", "--prices", prices, "--event-day", "2026-10-10"])
    seat = run_once.tool_seat_params(args)
    assert seat["event_study"]["event_day"] == "2026-10-10"
    assert "AAA" in seat["event_study"]["prices"]