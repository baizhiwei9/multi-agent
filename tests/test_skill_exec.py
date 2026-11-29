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


def _fresh(role):
    """用前把该角色的上下文整个清掉：缓存残留会让“首次未命中”这类断言假失败。"""
    import shutil
    shutil.rmtree(skill_exec.ctx_root() / role, ignore_errors=True)
    return role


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


def test_home_and_cwd_are_role_scoped(tmp_path):
    # 用脚本文件而不是 python -c：内联引号经 shlex 拆分后容易产出非 JSON，测的就不是隔离了
    script = tmp_path / "probe_env.py"
    script.write_text("import os,json;print(json.dumps({'home':os.environ['HOME'],"
                      "'cwd':os.getcwd(),'role':os.environ['ROLE_ID']}))", encoding="utf-8")
    role = _fresh("bond_technical")
    res = _run(role, f"{sys.executable} {script}")
    assert res["ok"], res.get("reason")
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
    """关键回归：隔离 HOME 后仍读同一份库——250 个交易日，不是 32 个。

    CI 没装 DataHub。以前这里 `pytest.skip`，等于 CI 从不验证这条。
    现在两种环境都要给结论：有 DataHub 就核 window/分位；没有就必须**明确 degraded
    并点名 data_hub**——缺依赖不许崩、也不许假装成功。
    """
    _fresh("risk_manager")
    res = skill_exec.run("risk_manager", "债券分析",
                         {"exec": {"cmd": f"{sys.executable} {REPO}/examples/detective_panel/bond_probe.py --json",
                                   "timeout_s": 180, "max_output_chars": 1200,
                                   "env": {"PYTHONPATH": str(REPO)}}},
                         date="2026-11-27")
    if res["ok"]:
        data = res["data"]
        assert data["window"] == 250, f"读到另一份库（window={data['window']}）"
        assert 0 <= data["pct_250d"] <= 1
        assert data.get("data_home")

    else:
        reason = str(res.get("reason") or "")
        assert "data_hub" in reason or "ModuleNotFoundError" in reason, \
            f"DataHub 缺失时必须点名缺什么，实际：{reason}"


def test_shared_skill_file_two_roles_two_contexts():
    # 仓库内夹具，不依赖工作区技能：CI 只 checkout 本仓库，依赖外部路径就等于 skip
    skill = Path(__file__).resolve().parent / "fixtures" / "skills" / "bond_demo" / "SKILL.md"
    assert skill.is_file(), "夹具缺失：tests/fixtures/skills/bond_demo/SKILL.md"
    spec = {"name": "债券分析", "path": str(skill), "sections": ["预测与 Slope 入口"],
            "max_chars": 400}
    from examples.detective_panel import skill_bind
    a = skill_bind.skill_block([spec], role="risk_manager", date="2026-11-27")
    b = skill_bind.skill_block([spec], role="bond_macro", date="2026-11-27")
    assert a == b                                    # 共用同一份只读技能
    assert skill_exec.role_ctx("risk_manager") != skill_exec.role_ctx("bond_macro")


def test_cache_hits_same_role_and_misses_across_roles_and_days():
    """缓存必须按角色、按日：跨角色复用就是隔离漏了；跨日复用就是拿昨天当今天。"""
    import shutil
    role = _fresh("cache_test_role")
    role_b = _fresh("cache_test_role_b")
    spec = {"exec": {"cmd": "echo {\"n\": 1}", "timeout_s": 20}}
    first = skill_exec.run(role, "示例", spec, date="2026-11-27")
    second = skill_exec.run(role, "示例", spec, date="2026-11-27")
    other_day = skill_exec.run(role, "示例", spec, date="2026-11-28")
    other_role = skill_exec.run(role_b, "示例", spec, date="2026-11-27")
    assert not first.get("cached")
    assert second.get("cached") is True
    assert not other_day.get("cached")
    assert not other_role.get("cached")


def test_cache_can_be_disabled_and_failures_are_not_cached():
    role = _fresh("cache_off_role")
    spec = {"exec": {"cmd": "echo ok", "timeout_s": 20, "cache_ttl_s": 0}}
    assert not skill_exec.run(role, "示例", spec, date="2026-11-27").get("cached")
    bad = {"exec": {"cmd": f"{sys.executable} -c \"import sys; sys.exit(2)\"", "timeout_s": 20}}
    r1 = skill_exec.run(role, "坏", bad, date="2026-11-27")
    r2 = skill_exec.run(role, "坏", bad, date="2026-11-27")
    assert r1["ok"] is False and r2["ok"] is False and not r2.get("cached")
