"""shell 执行技能的边界：只读放行、写操作拒绝、注入拒绝、超时截断、SSH 白名单。"""
import os

import pytest

from multi_agent.integrations import shell as S


@pytest.fixture()
def work(tmp_path):
    (tmp_path / "app.log").write_text("login ok\nlogout user=1\ndisconnect user=2\n",
                                      encoding="utf-8")
    (tmp_path / "src.py").write_text("import logging\nlogging.info('x')\n", encoding="utf-8")
    (tmp_path / "big.txt").write_text("\n".join(str(i) for i in range(50000)),
                                      encoding="utf-8")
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


def test_script_engines_and_find_exec_blocked(work):
    # sed 整个命令在拒绝名单，不再靠参数黑名单
    for cmd in ('sed -i s/ok/bad/ app.log', 'sed --in-place=.bak s/ok/bad/ app.log',
                "awk '{print $0 > \"/tmp/ma_shell_write.txt\"}' app.log"):
        r = S.run(cmd, cwd=str(work))
        assert r["ok"] is False and "拒绝名单" in r["blocked"], cmd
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
    r = S.run("cat big.txt", cwd=str(work), max_bytes=2000)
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


def test_absolute_and_parent_paths_blocked(work):
    for cmd in ("cat /etc/passwd", "grep -f /etc/passwd app.log",
                "ls ..", "cat ../outside.txt", "stat /etc/shadow"):
        r = S.run(cmd, cwd=str(work))
        assert r["ok"] is False, cmd
        assert "不在允许目录" in (r.get("blocked") or ""), (cmd, r)


def test_path_options_and_rg_pre_blocked(work):
    out = work / "ma_sort_out.txt"
    cases = (f"sort -o {out} app.log",
             f"sort -T {work} app.log",
             "rg --pre /bin/echo pattern app.log",
             f"diff -o {work}/ma_diff_out.txt app.log src.py",
             "date -s now")
    for cmd in cases:
        r = S.run(cmd, cwd=str(work))
        assert r["ok"] is False, cmd
        assert "不允许" in (r.get("blocked") or ""), (cmd, r)
    assert not out.exists()


def test_symlink_escape_blocked(work):
    link = work / "escape-link"
    try:
        os.symlink("/etc/passwd", link)
    except OSError:
        pytest.skip("当前平台不允许创建软链接")
    r = S.run("cat escape-link", cwd=str(work))
    assert r["ok"] is False and "不在允许目录" in (r.get("blocked") or "")


def test_legitimate_queries_still_work(work):
    r = S.run('grep -n "logout" app.log | wc -l', cwd=str(work))
    assert r["ok"] and r["stdout"].strip() == "1"
    r = S.run('grep -rn "logout" .', cwd=str(work))
    assert r["ok"] and "app.log" in r["stdout"]


def test_ssh_requires_remote_roots(work):
    os.environ["MULTI_AGENT_SSH_HOSTS"] = "10.0.0.*"
    os.environ.pop("MULTI_AGENT_SSH_ROOTS", None)
    try:
        r = S.ssh_run("10.0.0.5", "grep -c x app.log")
        assert r["ok"] is False and "远端可读目录" in r["error"]
    finally:
        os.environ.pop("MULTI_AGENT_SSH_HOSTS", None)


def test_ssh_remote_paths_validated(work):
    os.environ["MULTI_AGENT_SSH_HOSTS"] = "10.0.0.*"
    os.environ["MULTI_AGENT_SSH_ROOTS"] = "/srv/data"
    try:
        for cmd in ("cat /etc/passwd", "cat ../../etc/passwd",
                    "cat /srv/data/app.log | head -1"):
            r = S.ssh_run("10.0.0.5", cmd)
            assert r["ok"] is False, cmd
            why = (r.get("blocked") or "") + (r.get("error") or "")
            assert "远端参数路径" in why or "连接符" in why, (cmd, r)
    finally:
        os.environ.pop("MULTI_AGENT_SSH_HOSTS", None)
        os.environ.pop("MULTI_AGENT_SSH_ROOTS", None)


def test_role_manifest_declares_both_actions():
    roles = {r["name"]: r["actions"] for r in S.role_manifest()}
    assert roles == {"shell": ["run", "ssh"]}