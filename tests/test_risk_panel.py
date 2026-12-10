#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""风控评分面板：技能文件、席位绑定、探针契约。

覆盖：SKILL.md 七节齐全且能按名摘取、config/risk_panel.json 绑定可解析、
探针只输出 JSON（DataHub 杂音走 stderr）、取不到 datahub 时明确失败。
"""
from __future__ import annotations

import json
import re
import sys
import types
from pathlib import Path

import pytest

from examples.detective_panel import skill_bind
from examples.risk_panel import risk_score_probe as P

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "examples" / "risk_panel" / "skills" / "market_risk_score" / "SKILL.md"


def _config() -> dict:
    return json.loads((REPO / "config" / "risk_panel.json").read_text(encoding="utf-8"))


def test_skill_md_has_seven_sections_and_picks_cleanly():
    titles = [s["title"] for s in skill_bind.split_sections(
        skill_bind.strip_frontmatter(SKILL.read_text(encoding="utf-8")))]
    for name in ("这是什么", "口径", "你的用法", "输出契约", "硬规矩", "常见追问", "归口与产物"):
        assert any(name in t for t in titles), f"缺小节：{name}"

    spec = _config()["seats"]["stock_risk_manager"]["skills"][0]
    picked = skill_bind.pick_sections(SKILL.read_text(encoding="utf-8"),
                                      spec["sections"], spec["max_chars"])
    # 摘出来的块要能独立支撑风控席判断：给上限、给红灯否决
    assert "仓位上限" in picked and "红灯" in picked
    assert len(picked) <= spec["max_chars"]


def test_panel_config_binds_a_real_file_and_allowed_placeholders():
    cfg = _config()
    seat = cfg["seats"]["stock_risk_manager"]
    spec = seat["skills"][0]
    path = skill_bind.resolve_skill_file(spec["path"])
    assert path == SKILL.resolve()

    cmd = spec["exec"]["cmd"]
    assert "risk_score_probe.py" in cmd
    # exec.cmd 只允许白名单占位符，且命令写死在配置里（模型不能改）
    assert set(re.findall(r"\{(\w+)\}", cmd)) <= {"repo", "ctx", "role", "date"}
    assert (REPO / "examples" / "risk_panel" / "risk_score_probe.py").is_file()


def test_probe_missing_datahub_is_explicit(tmp_path, monkeypatch):
    monkeypatch.delenv("DATAHUB_PATH", raising=False)
    monkeypatch.delenv("DATAHUB_ROOT", raising=False)
    with pytest.raises(RuntimeError, match="datahub-multi-tier"):
        P.probe("", str(tmp_path / "nope"))


def _fake_datahub(monkeypatch):
    score = {"as_of": "20261127", "as_of_readable": "2026-11-27",
             "score": 57.0, "grade": "高风险", "position_cap": 20,
             "stance": "该减仓", "red_flag_hit": True,
             "red_flags": [{"key": "market_ma60", "hit": True}],
             "missing": ["ivix"], "weight_scale": 1.1494,
             "layers": {}, "coverage": {}}
    text = "总分 57.0 / 100　档位：高风险　全市场总仓位上限 20%"
    calls = {}

    def f_score(as_of=None, overrides=None):
        calls["score"] = as_of
        print("[sector_spot] 行业板块（模拟 data_hub 的脏 stdout）")
        return dict(score)

    def f_text(as_of=None, overrides=None):
        calls["text"] = as_of
        return text

    risk = types.ModuleType("data_hub.stocks.risk")
    risk.market_risk_score = f_score
    risk.market_risk_text = f_text
    core = types.ModuleType("data_hub.core")
    dbpath = types.ModuleType("data_hub.core.dbpath")
    dbpath.resolve_db_path = lambda: "/tmp/fake.db"
    monkeypatch.setitem(sys.modules, "data_hub", types.ModuleType("data_hub"))
    monkeypatch.setitem(sys.modules, "data_hub.stocks.risk", risk)
    monkeypatch.setitem(sys.modules, "data_hub.core", core)
    monkeypatch.setitem(sys.modules, "data_hub.core.dbpath", dbpath)
    return calls, text


def test_probe_contract_and_stdout_is_clean_json(tmp_path, monkeypatch, capsys):
    calls, text = _fake_datahub(monkeypatch)
    monkeypatch.setattr(P, "_datahub_root", lambda explicit="": tmp_path)

    out = P.probe("2026-11-27", "")
    assert out["ok"] is True
    assert out["as_of"] == "2026-11-27" and out["as_of_raw"] == "20261127"
    assert out["score"] == 57.0 and out["position_cap"] == 20
    assert out["text"] == text and out["meta"]["source"] == "data_hub.stocks.risk"
    assert calls == {"score": "2026-11-27", "text": "2026-11-27"}
    assert capsys.readouterr().out == ""
