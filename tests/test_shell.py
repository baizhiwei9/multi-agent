"""shell 执行技能的边界：只读放行、写操作拒绝、注入拒绝、超时截断、SSH 白名单。"""
import os

import pytest

from multi_agent.integrations import shell as S


@pytest.fixture()
def work(tmp_path):
    (tmp_path / "app.log").write_text("login ok\nlogout user=1\ndisconnect user=2\n",
                                      encoding="utf-8")
    (tmp_path / "src.py").write_text("import logging\nlogging.info('x')\n", encoding="utf-8")
    old = os.environ.get("MULTI_AGENT_SHELL_ROOTS")
    os.environ["MULTI_AGENT_SHELL_ROOTS"] = str(tmp_path)
    yield tmp_path
    if old is None:
        os.environ.pop("MULTI_AGENT_SHELL_ROOTS", None)
    else:
        os.environ["MULTI_AGENT_SHELL_ROOTS"] = old


def test_grep_is_allowed(work):
    r = S.run('grep -n "logout" app.log', cwd=str(work))
    assert r["ok"] and r["metrics"]["rc"] == 0
    assert "logout" in r["stdout"]


def test_write_commands_blocked(work):
    for cmd in ("rm -rf app.log", "sudo ls", "cp app.log /tmp/x", "chmod 777 app.log"):
        r = S.run(cmd, cwd=str(work))
        assert r["ok"] is False, cmd
        assert "拒绝名单" in r.get("blocked", "") or "白名单" in r.get("blocked", "")


def test_sed_inplace_and_find_exec_blocked(work):
    a = S.run('sed -i s/ok/bad/ app.log', cwd=str(work))
    assert a["ok"] is False and "-i" in a["blocked"]
    b = S.run('find . -exec rm {} ;', cwd=str(work))
    assert b["ok"] is False


def test_injection_rejected(work):
    for cmd in ('grep -n "x" app.log; rm -rf /', 'grep -n "x" app.log && rm app.log',
                'grep -n "x" $(cat /etc/passwd)'):
        r = S.run(cmd, cwd=str(work))
        assert r["ok"] is False, cmd


def test_cwd_outside_roots_blocked(work):
    r = S.run("ls", cwd="/")
    assert r["ok"] is False and "不在允许目录" in r["error"]


def test_timeout_reported(work):
    r = S.run("sleep 5", cwd=str(work), timeout=1, allow_extra=("sleep",))
    assert r["ok"] is False and r.get("timed_out")


def test_output_truncated(work):
    r = S.run("awk 'BEGIN{for(i=0;i<50000;i++)print i}'", cwd=str(work), max_bytes=2000)
    assert r["ok"] and r["metrics"]["truncated"] is True
    assert "truncated" in r["stdout"]


def test_ssh_disabled_by_default(work):
    os.environ.pop("MULTI_AGENT_SSH_HOSTS", None)
    r = S.ssh_run("10.0.0.5", "grep -c x app.log")
    assert r["ok"] is False and "未启用" in r["error"]


def test_ssh_host_not_in_allowlist(work):
    os.environ["MULTI_AGENT_SSH_HOSTS"] = "10.0.0.1,10.0.0.2"
    try:
        r = S.ssh_run("10.0.0.9", "grep -c x app.log")
        assert r["ok"] is False and "不在白名单" in r["error"]
    finally:
        os.environ.pop("MULTI_AGENT_SSH_HOSTS", None)


def test_ssh_wildcard_accepts_but_still_checks_command(work):
    os.environ["MULTI_AGENT_SSH_HOSTS"] = "10.0.0.*"
    try:
        r = S.ssh_run("10.0.0.5", "rm -rf /")
        assert r["ok"] is False and "拒绝名单" in r.get("blocked", "")
    finally:
        os.environ.pop("MULTI_AGENT_SSH_HOSTS", None)