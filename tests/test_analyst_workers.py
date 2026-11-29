"""行业分析师席位：两位（电子/医药）与 Supervisor 同一 worker，且不预设立场。"""
from __future__ import annotations

import pytest

from examples.detective_panel import project as P
import trade_agent as T


def test_two_analyst_seats_declared():
    names = [p["name"] for p in P.DETECTIVES]
    assert sum("分析师" in n for n in names) == 2
    seats = [p for p in P.DETECTIVES if "分析师" in p["name"]]
    assert {s["capability"] for s in seats} == {"analyst_electronics", "analyst_pharma"}
    assert all(s.get("side") == "ANALYST" for s in seats)


def test_analyst_prompt_is_neutral():
    seat = next(p for p in P.DETECTIVES if "电子" in p["name"])
    prompt = P._prompt_for(seat, {"topic": "t", "evidence": {}, "round": 1})
    assert "行业分析师" in prompt and "不预设立场" in prompt
    # 不写成“你这一席负责反对”
    assert "负责**反对**" not in prompt


def test_manifests_include_analysts_on_same_worker():
    caps = {m["name"] for m in P.install().manifests()}
    assert {"analyst_electronics", "analyst_pharma", "supervisor"} <= caps


def test_trade_agent_participants_six():
    assert len(T.PARTICIPANTS) == 6
    caps = {p["capability"] for p in T.PARTICIPANTS}
    assert {"analyst_electronics", "analyst_pharma"} <= caps


def test_sector_snapshot_marks_missing(monkeypatch):
    def fake(sym):
        if sym == "sh512010":
            raise RuntimeError("boom")
        return [(f"2026-11-{i + 1:02d}", 100.0 + i, None) for i in range(30)]

    monkeypatch.setattr(T, "_sina_series", fake)
    out = T.sector_snapshot()
    assert out["items"]["电子（半导体）"]["above_ma20"] is True
    assert "医药" in out["missing"]
