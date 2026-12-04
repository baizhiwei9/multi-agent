"""run_once 的工具席编排：参数装配、读不动就早退、跳过时不假装跑过。

盯三件事：

1. `--prices / --baskets / --event-day / --scenarios` 能装成两个席位要的 payload；
2. 文件读不动 → **在跑 debate 之前**退出（跑完半局才发现路径写错，那是最贵的错）；
3. 不给输入 → 两个席位传 `None`（run() 里落成 `skipped`，报告写"未产出"，不是编个数）。
"""
from __future__ import annotations

import json
import inspect

import pytest

from examples.detective_panel import run_once as RO

_OUT_KEYS = {
    "panel": {"decision": "NEUTRAL", "rounds": 1, "transcript": []},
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


def _prices():
    rows, out = [], {}
    for i in range(12):
        rows.append({"date": f"2026-11-{i + 2:02d}", "close": 100.0 + i})
    out["AAA"] = rows
    out["BBB"] = [{"date": r["date"], "close": 100.0 + i * 0.5} for i, r in enumerate(rows)]
    return out


def test_run_accepts_tool_seat_payloads():
    """两个席位是 run() 的可选入参，缺省 None（不是必填）。"""
    sig = inspect.signature(RO.run)
    for name in ("event_study", "scenario"):
        assert name in sig.parameters
        assert sig.parameters[name].default is None


def test_load_json_arg_reads_and_fails_loudly(tmp_path):
    good = _write(tmp_path, "ok.json", {"a": 1})
    assert RO._load_json_arg(good, "测试文件") == {"a": 1}
    assert RO._load_json_arg(None, "测试文件") is None

    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        RO._load_json_arg(str(bad), "价格文件")
    assert "不是合法 JSON" in str(exc.value)

    with pytest.raises(SystemExit) as exc2:
        RO._load_json_arg(str(tmp_path / "absent.json"), "价格文件")
    assert "读不到" in str(exc2.value)


def test_bad_prices_exit_before_debate_runs(tmp_path, monkeypatch):
    """价格文件坏了：钱还没花就该停下，不许跑完 debate 才报错。"""
    bad = tmp_path / "prices.json"
    bad.write_text("{not json", encoding="utf-8")
    called = []
    monkeypatch.setattr(RO, "run", lambda *a, **k: called.append(1) or dict(_OUT_KEYS))
    with pytest.raises(SystemExit):
        RO.main(["--topic", "测试", "--prices", str(bad)])
    assert called == []


def test_no_inputs_pass_none(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(seen))
    assert RO.main(["--topic", "测试"]) in (0, 1)
    assert seen["event_study"] is None
    assert seen["scenario"] is None


def test_full_payload_wiring(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(seen))
    cases = [{"id": "A", "prob": 0.6, "weights": {"甲": 0.7, "乙": 0.3}},
             {"id": "B", "prob": 0.4, "weights": {"甲": 0.3, "乙": 0.7}}]
    RO.main(["--topic", "测试",
             "--prices", _write(tmp_path, "p.json", _prices()),
             "--baskets", _write(tmp_path, "b.json", {"甲": ["AAA"], "乙": ["BBB"]}),
             "--event-day", "2026-11-10",
             "--benchmark", "AAA",
             "--history-events", _write(tmp_path, "h.json", ["2026-10-10"]),
             "--factors", _write(tmp_path, "f.json", _prices()),
             "--decompose",
             "--scenarios", _write(tmp_path, "s.json", cases),
             "--scenario-delta", "0.2",
             "--scenario-before", _write(tmp_path, "before.json", {"甲": 0.5, "乙": 0.5})])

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


def test_scenarios_missing_leaves_scenario_none(tmp_path, monkeypatch):
    """只给事件研究的输入：情景合成拿 None，不被半套参数带上路。"""
    seen: dict = {}
    monkeypatch.setattr(RO, "run", _fake_run(seen))
    RO.main(["--topic", "测试",
             "--prices", _write(tmp_path, "p.json", _prices()),
             "--baskets", _write(tmp_path, "b.json", {"甲": ["AAA"]}),
             "--event-day", "2026-11-10"])
    assert seen["scenario"] is None
    assert seen["event_study"]["event_day"] == "2026-11-10"


def test_main_prints_skipped_reason(monkeypatch, capsys):
    """跳过要打印原因——报告里"没跑"和"跑了没得出"是两件事。"""
    monkeypatch.setattr(RO, "run", _fake_run({}))
    RO.main(["--topic", "测试"])
    out = capsys.readouterr().out
    assert "事件研究：跳过" in out
    assert "情景合成：跳过" in out

class _FakeClient:
    def __init__(self, task=None, exc=None):
        self.task, self.exc = task, exc

    def submit(self, *args, **kwargs):
        if self.exc:
            raise self.exc
        return self.task


class _FakeWorker:
    def __init__(self, task=None, exc=None):
        self.client = _FakeClient(task=task, exc=exc)


def test_seat_failure_becomes_degraded_not_empty_dict():
    """任务失败 / 抛异常 / 返回非 dict：都要落成 degraded，不能返回 `{}` 冒充成功。"""
    failed = RO._seat(_FakeWorker(task={"state": "failed", "error": "boom"}),
                      "cap", "act", {}, 1, "事件研究官")
    assert failed["ok"] is False and failed["degraded"] is True
    assert "boom" in failed["reason"]

    crashed = RO._seat(_FakeWorker(exc=RuntimeError("端点炸了")),
                       "cap", "act", {}, 1, "事件研究官")
    assert crashed["ok"] is False and crashed["degraded"] is True
    assert "RuntimeError" in crashed["reason"]

    weird = RO._seat(_FakeWorker(task={"state": "succeeded", "result": None}),
                     "cap", "act", {}, 1, "情景合成官")
    assert weird["ok"] is False and weird["degraded"] is True


def test_seat_success_passes_result_through():
    ok = {"ok": True, "baskets": [{"name": "甲"}]}
    out = RO._seat(_FakeWorker(task={"state": "succeeded", "result": ok}),
                   "cap", "act", {}, 1, "事件研究官")
    assert out == ok


def test_load_json_arg_validates_shape(tmp_path):
    """形状不对也在跑 debate 前退出：--prices 给成数组、--scenarios 给成对象都算错。"""
    arr = _write(tmp_path, "arr.json", [1, 2])
    with pytest.raises(SystemExit) as exc:
        RO._load_json_arg(arr, "价格文件", expect="dict")
    assert "顶层必须是 JSON 对象" in str(exc.value)

    obj = _write(tmp_path, "obj.json", {"a": 1})
    with pytest.raises(SystemExit) as exc2:
        RO._load_json_arg(obj, "情形文件", expect="list")
    assert "顶层必须是 JSON 数组" in str(exc2.value)


def test_main_prints_unproduced_for_failed_seats(monkeypatch, capsys):
    """失败路径打印「未产出」，不能打印成「0 个篮子 × 0 个窗口」。"""
    fake = dict(_OUT_KEYS)
    fake["event_study"] = {"ok": False, "degraded": True, "reason": "任务失败"}
    fake["scenario"] = {"ok": False, "degraded": True, "reason": "情形概率合计 1.4"}
    monkeypatch.setattr(RO, "run", lambda *a, **k: dict(fake))
    RO.main(["--topic", "测试"])
    out = capsys.readouterr().out
    assert "事件研究：未产出（任务失败）" in out
    assert "情景合成：未产出（情形概率合计 1.4）" in out
    assert "0 个篮子" not in out
