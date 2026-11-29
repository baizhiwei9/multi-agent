"""技术面板：探针路径可解析 + 报告必须含风控结论。"""
from __future__ import annotations

from examples.detective_panel import skill_exec
from examples.tech_panel.run_panel import report


def test_techanly_root_honors_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TECHANLY_ROOT", str(tmp_path))
    assert skill_exec.techanly_root() == tmp_path


def test_techanly_root_missing_env_is_none_or_found(tmp_path, monkeypatch):
    """没配 env 时：找到真实目录就返回，找不到返回 None（不能瞎编路径）。"""
    monkeypatch.setenv("TECHANLY_ROOT", str(tmp_path / "nope"))
    assert skill_exec.techanly_root() is None


def _row(role, ok=True, data=None, reason=""):
    return {"role": role, "name": role, "ok": ok,
            "results": [{"ok": ok, "data": data, "reason": reason}]}


RISK = {"asof": "2026-11-27", "action": "清仓", "view": "中性", "score": -0.5,
        "risk": ["跌破MA40", "MA40<MA160"], "why": ["均线偏空", "MACD金叉"]}


def test_report_puts_risk_conclusion_first_class():
    md = report([_row("stock_technical", data={"view": "中性"}),
                 _row("risk_manager", data=RISK),
                 _row("debate_technical", data={"view": "中性"})], "2026-11-29")
    assert "## 风控结论（优先看）" in md
    assert "**动作**：清仓" in md
    assert "跌破MA40" in md
    assert "| risk_manager | ok | 中性 | 清仓 |" in md


def test_report_says_missing_when_risk_degraded():
    md = report([_row("risk_manager", ok=False, reason="退出码 2：找不到探针")], "2026-11-29")
    assert "**未取得风控结论**" in md
    assert "找不到探针" in md


def test_report_without_risk_seat_is_explicit():
    md = report([_row("stock_technical", data={"view": "中性"})], "2026-11-29")
    assert "没有派风控席" in md