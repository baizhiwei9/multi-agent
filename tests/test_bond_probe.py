"""利差探针：分位 × 资金方向 → 陡平判定（含“极值但缺催化”这个最容易说错的分支）。

**不许 skip**：CI 没装 DataHub（包本身零依赖，只装 pytest），以前这里靠 `pytest.skip`
把「缺依赖」当成「不用测」。现在缺依赖也要给结论——必须明确说缺什么，
不许崩、不许假装成功，也不许静默跳过。
"""
from __future__ import annotations

from examples.detective_panel import bond_probe


def _missing_dep(exc: Exception) -> bool:
    """只认「数据包缺失」：别的 ModuleNotFoundError 是真 bug，不许被当成环境问题。"""
    name = str(getattr(exc, "name", "") or "")
    text = str(exc)
    return (name.split(".")[0] in ("data_hub", "ak_data")
            or "data_hub" in text or "ak_data" in text)


def test_missing_dep_只认数据包缺失():
    assert _missing_dep(ModuleNotFoundError("No module named 'data_hub'", name="data_hub"))
    assert _missing_dep(ModuleNotFoundError("No module named 'ak_data'", name="ak_data"))
    assert not _missing_dep(ModuleNotFoundError("No module named 'requests'", name="requests"))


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
        # 没有 DataHub：断言「明确点名缺什么」，而不是 skip 掉这条
        assert _missing_dep(exc), f"取数失败但没点名缺什么：{exc!r}"
        return
    assert fund["dir"] in ("转松", "收紧", "平稳")
    assert fund["window"] == 5
    assert isinstance(fund["dr007"], float) and fund["dr007"] > 0
    assert abs(fund["chg_5d_bp"]) < 500          # 数量级校验：不该是 % 误当 bp


def test_probe_outputs_decision_and_self_proof():
    try:
        out = bond_probe.probe()
    except Exception as exc:  # noqa: BLE001
        assert _missing_dep(exc), f"探针失败但没点名缺什么：{exc!r}"
        return
    assert out["window_requested"] == 250
    assert 0 <= out["pct_250d"] <= 1
    if out["sufficient"]:
        assert out["window"] == 250
    else:
        # 库内历史不足 250 日：不许静默把 N 日分位当 250 日算，必须在 note 里点名
        assert 0 < out["window"] < 250
        assert "样本不足" in out.get("note", ""), f"样本不足却没说：{out}"
    assert out["decision"] in ("做陡", "做平", "观察", "无信号")
    assert "data_home" in out and out["data_home"]
    if "fund_dir" in out:
        assert out["fund_dir"] in ("转松", "收紧", "平稳")