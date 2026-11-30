"""技术面板：探针路径可解析 + 占位符替换 + 报告必须含风控结论（且同标的）。"""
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
    assert "| risk_manager | - | ok | 中性 | 清仓 |" in md


def test_report_flags_symbol_mismatch():
    """风控验 A、股票席看 B：必须明写不能套用，不许让读者以为在验证上一行。"""
    md = report([_row("stock_technical", data={"code": "000300.SH", "view": "中性"}),
                 _row("risk_manager", data=dict(RISK, code="588000"))], "2026-11-29")
    assert "标的不一致" in md
    assert "588000" in md and "000300.SH" in md


def test_report_confirms_same_symbol():
    md = report([_row("stock_technical", data={"code": "000300.SH", "view": "中性"}),
                 _row("risk_manager", data=dict(RISK, code="000300.SH"))], "2026-11-29")
    assert "同一标的（000300.SH）" in md
    assert "标的不一致" not in md


def test_report_says_missing_when_risk_degraded():
    md = report([_row("risk_manager", ok=False, reason="退出码 2：找不到探针")], "2026-11-29")
    assert "**未取得风控结论**" in md
    assert "找不到探针" in md


def test_report_without_risk_seat_is_explicit():
    md = report([_row("stock_technical", data={"view": "中性"})], "2026-11-29")
    assert "没有派风控席" in md


def test_unresolved_placeholder_degrades():
    """占位符没人给值 → 这次 degraded 并说清缺什么，不能把 `{code}` 当参数喂给脚本。"""
    res = skill_exec.run("_t_ph", "占位符", {"exec": {"cmd": "echo {code}"}}, date="2026-11-29")
    assert res["ok"] is False
    assert "未解析的占位符" in res["reason"]


def test_params_are_substituted_into_cmd():
    """同一个技能、同一条命令，靠 params 换标的——这是风控与股票席同标的的唯一通道。"""
    spec = {"exec": {"cmd": "python3 -c \"import json,sys;print(json.dumps({'code': sys.argv[1]}))\" {code}"}}
    res = skill_exec.run("_t_params", "带参", spec, date="2026-11-30",
                         params={"code": "000300.SH"})
    assert res["ok"] is True
    assert res["data"] == {"code": "000300.SH"}