"""run_topic 也要能接两个工具席：四个参数真进 run()，读不动就在跑之前退出。

run_topic 是「一句话入口」，run_once 是「全参数入口」。两条 CLI 如果各自解析
同一份 JSON，最容易出现「run_once 报错、run_topic 静默跳过」的分叉，所以这里
除了盯 run_topic 本身的装配，还钉了一条**两边 payload 完全一致**。
"""
from __future__ import annotations

import json

import pytest

from examples.detective_panel import run_once as RO
from examples.detective_panel import run_topic as RT

_OUT_KEYS = {
    "panel": {"decision": "NEUTRAL", "rounds": 1, "transcript": [],
              "stopped_reason": "测试"},
    "stats": {"calls": 0, "in": 0, "out": 0},
    "markdown": "（报告）",
    "news": {},
    "event_study": {"skipped": True, "reason": "未给输入"},
    "scenario": {"skipped": True, "reason": "未给输入"},
    "simulated": False,
    "cost_off": {"total_yuan": 0.0},
    "cost_peak": {"total_yuan": 0.0},
}


def _fake_run(seen: dict):
    def fake(*args, **kwargs):
        seen.update(kwargs)
        seen["_positional"] = args
        return dict(_OUT_KEYS)
    return fake


def _write(tmp_path, name: str, payload) -> str:
    p = tmp_path / name
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(p)


def _prices() -> dict:
    rows = [{"date": f"2026-11-{i + 2:02d}", "close": 100.0 + i} for i in range(12)]
    return {"AAA": rows,
            "BBB": [{"date": r["date"], "close": 100.0 + i * 0.5}
                    for i, r in enumerate(rows)]}


def _base(tmp_path):
    """run_topic 的最小可跑参数：不取新闻、不跑财报日历、报告写 tmp。"""
    return ["测试议题", "--no-fetch", "--no-earnings",
            "--out-dir", str(tmp_path)]


def _tool_args(tmp_path):
    return [
        "--prices", _write(tmp_path, "p.json", _prices()),
        "--baskets", _write(tmp_path, "b.json", {"甲": ["AAA"], "乙": ["BBB"]}),
        "--event-day", "2026-11-10",
        "--benchmark", "AAA",
        "--history-events", _write(tmp_path, "h.json", ["2026-10-10"]),
        "--factors", _write(tmp_path, "f.json", _prices()),
        "--decompose",
        "--scenarios", _write(tmp_path, "s.json", [
            {"id": "A", "prob": 0.6, "weights": {"甲": 0.7, "乙": 0.3}},
            {"id": "B", "prob": 0.4, "weights": {"甲": 0.3, "乙": 0.7}}]),
        "--scenario-delta", "0.2",
        "--scenario-before", _write(tmp_path, "before.json", {"甲": 0.5, "乙": 0.5}),
    ]


def test_run_topic_passes_tool_seat_payloads(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(seen))
    assert RT.main(_base(tmp_path) + _tool_args(tmp_path)) == 0

    es = seen["event_study"]
    assert es["event_day"] == "2026-11-10"
    assert es["benchmark"] == "AAA"
    assert es["baskets"]["甲"] == ["AAA"]
    assert es["history_events"] == ["2026-10-10"]
    assert es["decompose"] is True
    assert "prices" in es and "factors" in es

    sc = seen["scenario"]
    assert [row["id"] for row in sc["scenarios"]] == ["A", "B"]
    assert sc["delta"] == 0.2
    assert sc["before"] == {"甲": 0.5, "乙": 0.5}


def test_run_topic_without_inputs_passes_none(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(seen))
    RT.main(_base(tmp_path))
    assert seen["event_study"] is None
    assert seen["scenario"] is None


def test_run_topic_bad_prices_exits_before_run(tmp_path, monkeypatch):
    """价格文件坏了：钱还没花就该停，不许跑完 debate 才报路径错。"""
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    called = []
    monkeypatch.setattr(RO, "run",
                        lambda *a, **k: called.append(1) or dict(_OUT_KEYS))
    with pytest.raises(SystemExit) as exc:
        RT.main(_base(tmp_path) + ["--prices", str(bad)])
    assert "不是合法 JSON" in str(exc.value)
    assert called == []


def test_run_topic_rejects_wrong_top_level_shape(tmp_path, monkeypatch):
    """--prices 给成数组：形状错也在跑之前退出（和 run_once 同一条规则）。"""
    arr = _write(tmp_path, "arr.json", [1, 2])
    called = []
    monkeypatch.setattr(RO, "run",
                        lambda *a, **k: called.append(1) or dict(_OUT_KEYS))
    with pytest.raises(SystemExit) as exc:
        RT.main(_base(tmp_path) + ["--prices", arr])
    assert "顶层必须是 JSON 对象" in str(exc.value)
    assert called == []


def test_run_topic_and_run_once_build_the_same_payload(tmp_path, monkeypatch):
    """同一组参数，两条入口装出来的 payload 必须一模一样。"""
    common = _tool_args(tmp_path)

    a: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(a))
    RT.main(_base(tmp_path) + common)

    b: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(b))
    RO.main(["--topic", "测试"] + common)

    assert a["event_study"] == b["event_study"]
    assert a["scenario"] == b["scenario"]


def test_run_topic_prints_skipped_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(RO, "run", _fake_run({}))
    RT.main(_base(tmp_path))
    out = capsys.readouterr().out
    assert "事件研究：跳过" in out
    assert "情景合成：跳过" in out
