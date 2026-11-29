"""利差探针：分位 × 资金方向 → 陡平判定（含“极值但缺催化”这个最容易说错的分支）。"""
from __future__ import annotations

import pytest

from examples.detective_panel import bond_probe


def test_decide_needs_fund_direction_for_signal():
    assert bond_probe.decide(0.05, "转松")[1] == "做陡"
    assert bond_probe.decide(0.95, "收紧")[1] == "做平"


def test_decide_extreme_without_catalyst_stays_watch():
    state, action = bond_probe.decide(0.05, "平稳")
    assert action == "观察" and "缺催化" in state
    state, action = bond_probe.decide(0.95, "平稳")
    assert action == "观察" and "缺催化" in state


def test_decide_middle_is_no_signal():
    assert bond_probe.decide(0.5, "转松")[1] == "无信号"


def test_fund_direction_uses_5d_change_and_ma20():
    try:
        fund = bond_probe.fund_direction()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"DR007 不可用：{exc}")
    assert fund["dir"] in ("转松", "收紧", "平稳")
    assert fund["window"] == 5
    assert isinstance(fund["dr007"], float) and fund["dr007"] > 0
    assert abs(fund["chg_5d_bp"]) < 500          # 数量级校验：不该是 % 误当 bp


def test_probe_outputs_decision_and_self_proof():
    try:
        out = bond_probe.probe()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"DataHub 不可用：{exc}")
    assert out["window"] == 250
    assert 0 <= out["pct_250d"] <= 1
    assert out["decision"] in ("做陡", "做平", "观察", "无信号")
    assert "data_home" in out and out["data_home"]
    if "fund_dir" in out:
        assert out["fund_dir"] in ("转松", "收紧", "平稳")
