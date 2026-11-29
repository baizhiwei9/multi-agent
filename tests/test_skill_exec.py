"""技能可执行 + 角色上下文隔离。

三条不能退让的：
1. 共享：同一份技能文件可被多角色绑定（只读）；
2. 隔离：cwd / HOME / TMPDIR 按角色分开，密钥不传子进程；
3. 数据源不串：路径类变量显式传，否则会读到另一份空库还“看起来成功”。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from examples.detective_panel import skill_exec

REPO = Path(__file__).resolve().parents[1]


def _run(role, cmd, **kw):
    spec = {"exec": {"cmd": cmd, "timeout_s": kw.pop("timeout_s", 30), **kw}}
    return skill_exec.run(role, "探针", spec, date="2026-11-27")


def test_role_ctx_is_per_role():
    a, b = skill_exec.role_ctx("risk_manager"), skill_exec.role_ctx("bond_macro")
    assert a != b and a.is_dir() and b.is_dir()
    assert a.parent == b.parent == skill_exec.ctx_root()


def test_secrets_never_reach_child(monkeypatch):
    monkeypatch.setenv("LLM_TOKEN", "sk-should-not-leak")
    monkeypatch.setenv("TUSHARE_TOKEN", "tok-should-not-leak")
    code = "import os,json;print(json.dumps({k:v for k,v in os.environ.items() if 'TOKEN' in k}))"
    res = _run("risk_manager", f"{sys.executable} -c \"{code}\"")
    assert res["ok"], res
    assert "sk-should-not-leak" not in res["text"]
    assert "tok-should-not-leak" not in res["text"]


def test_home_and_cwd_are_role_scoped():
    code = "import os,json;print(json.dumps({'home':os.environ['HOME'],'cwd':os.getcwd(),'role':os.environ['ROLE_ID']}))"
    res = _run("bond_technical", f"{sys.executable} -c \"{code}\"")
    data = res["data"]
    assert data["role"] == "bond_technical"
    assert Path(data["cwd"]) == skill_exec.role_ctx("bond_technical")
    assert Path(data["home"]) == skill_exec.role_ctx("bond_technical")
    assert Path(data["home"]) != Path(os.path.expanduser("~"))   # 不落到真实 HOME


def test_timeout_is_degraded_not_crash():
    res = _run("risk_manager", "sleep 5", timeout_s=1)
    assert res["ok"] is False and "超时" in res["reason"]
    assert skill_exec.render(res).startswith("【技能实测：探针】未执行")


def test_nonzero_exit_reports_reason():
    res = _run("risk_manager", f"{sys.executable} -c \"import sys; sys.exit(3)\"")
    assert res["ok"] is False and "退出码 3" in res["reason"]


def test_plain_text_output_is_kept():
    res = _run("risk_manager", "echo 不是JSON")
    assert res["ok"] and res["data"] is None and "不是JSON" in res["text"]


def test_data_roots_passed_so_probe_reads_same_db():
    """关键回归：隔离 HOME 后仍读同一份库——250 个交易日，不是 32 个。"""
    res = skill_exec.run("risk_manager", "债券分析",
                         {"exec": {"cmd": f"{sys.executable} {REPO}/examples/detective_panel/bond_probe.py --json",
                                   "timeout_s": 180, "max_output_chars": 1200,
                                   "env": {"PYTHONPATH": str(REPO)}}},
                         date="2026-11-27")
    if not res["ok"]:
        import pytest
        pytest.skip(f"DataHub 不可用：{res['reason']}")
    data = res["data"]
    assert data["window"] == 250, f"读到另一份库（window={data['window']}）"
    assert 0 <= data["pct_250d"] <= 1
    assert data.get("data_home")


def test_shared_skill_file_two_roles_two_contexts():
    skill = REPO.parent.parent / "skills" / "user" / "债券分析" / "SKILL.md"
    if not skill.is_file():
        import pytest
        pytest.skip("技能文件不在预期位置")
    spec = {"name": "债券分析", "path": str(skill), "sections": ["预测与 Slope 入口"],
            "max_chars": 400}
    from examples.detective_panel import skill_bind
    a = skill_bind.skill_block([spec], role="risk_manager", date="2026-11-27")
    b = skill_bind.skill_block([spec], role="bond_macro", date="2026-11-27")
    assert a == b                                    # 共用同一份只读技能
    assert skill_exec.role_ctx("risk_manager") != skill_exec.role_ctx("bond_macro")
