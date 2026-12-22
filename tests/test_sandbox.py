"""沙箱隔离回归：namespace 优先、process 降级、默认不原地跑。"""
from __future__ import annotations

import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from multi_agent.integrations import release_test, repo_tests, sandbox
from multi_agent.integrations.sandbox import (
    Sandbox,
    SandboxError,
    probe_bwrap,
    run_isolated,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    # 这条用例故意往 cwd 写文件：没有隔离时它会落到真实仓里
    (root / "tests" / "test_writes.py").write_text(
        "from pathlib import Path\n"
        "def test_write():\n"
        "    Path('artifact.txt').write_text('x')\n"
        "    assert True\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _shard(repo: Path, shard_id: str = "s1") -> dict:
    return {"repo_root": str(repo), "files": ["tests/test_writes.py"],
            "shard_id": shard_id, "timeout_s": 120}


@pytest.fixture()
def fake_bwrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """可控 bwrap：解析 --bind/--chdir，把 /sandbox 映射回沙箱副本后执行命令。"""
    path = tmp_path / "fake-bwrap"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "if '--' in argv:\n"
        "    i = argv.index('--')\n"
        "    opts, cmd = argv[:i], argv[i+1:]\n"
        "else:\n"
        "    opts, cmd = argv, []\n"
        "bind = None\n"
        "chdir = None\n"
        "j = 0\n"
        "while j < len(opts):\n"
        "    if opts[j] == '--bind' and j + 2 < len(opts):\n"
        "        if opts[j+2] == '/sandbox':\n"
        "            bind = opts[j+1]\n"
        "        j += 3\n"
        "        continue\n"
        "    if opts[j] == '--chdir' and j + 1 < len(opts):\n"
        "        chdir = opts[j+1]\n"
        "        j += 2\n"
        "        continue\n"
        "    j += 1\n"
        "if bind is None:\n"
        "    sys.exit(0)\n"
        "root = Path(bind)\n"
        "def remap(value):\n"
        "    if value == '/sandbox':\n"
        "        return str(root)\n"
        "    if value.startswith('/sandbox/'):\n"
        "        return str(root / value[len('/sandbox/'):])\n"
        "    return value\n"
        "env = {k: remap(v) for k, v in os.environ.items()}\n"
        "cwd = remap(chdir or '/sandbox/repo')\n"
        "if not cmd:\n"
        "    sys.exit(0)\n"
        "os.chdir(cwd)\n"
        "os.execvpe(cmd[0], cmd, env)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    monkeypatch.setenv("MULTI_AGENT_BWRAP", str(path))
    return path


# ---- 低安全后端（worktree/copy）仍然可用 ----

def test_process_backend_write_does_not_touch_source(repo: Path) -> None:
    before = _git(repo, "status", "--porcelain").stdout
    with Sandbox(repo, name="unit", backend="worktree") as box:
        (box.path / "junk.txt").write_text("x", encoding="utf-8")
        assert (box.path / "junk.txt").is_file()
        assert not (repo / "junk.txt").exists()
        root = box.root
    assert root is not None and not root.exists()
    assert _git(repo, "status", "--porcelain").stdout == before


def test_env_is_whitelisted_and_home_inside(repo: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATAHUB_ROOT", "/real/data")
    monkeypatch.setenv("MY_SECRET_TOKEN", "secret")
    with Sandbox(repo, name="env", backend="worktree") as box:
        env = box.env()
        assert "DATAHUB_ROOT" not in env
        assert "MY_SECRET_TOKEN" not in env
        assert Path(env["HOME"]).is_relative_to(box.root)
        assert Path(env["TMPDIR"]).is_relative_to(box.root)
        assert env["PYTHONPATH"] == str(box.path)
        assert env["PYTHONNOUSERSITE"] == "1"


def test_env_extra_expands_sandbox_placeholder(repo: Path) -> None:
    with Sandbox(repo, backend="worktree",
                 env_extra={"DATAHUB_ROOT": "{sandbox}/data"}) as box:
        assert box.env()["DATAHUB_ROOT"] == str(box.root / "data")


def test_dirty_workspace_visible_and_untouched(repo: Path) -> None:
    target = repo / "tests" / "test_ok.py"
    target.write_text("def test_ok():\n    assert True  # dirty\n", encoding="utf-8")
    with Sandbox(repo, name="dirty", backend="worktree") as box:
        assert "dirty" in (box.path / "tests" / "test_ok.py").read_text(encoding="utf-8")
        assert box.info()["dirty"] is True
    # git stash create 只造临时 commit，不改工作区
    assert "dirty" in target.read_text(encoding="utf-8")


def test_untracked_files_are_copied(repo: Path) -> None:
    (repo / "extra.txt").write_text("u", encoding="utf-8")
    with Sandbox(repo, name="untracked", backend="worktree") as box:
        assert (box.path / "extra.txt").read_text(encoding="utf-8") == "u"


def test_close_removes_worktree_registration(repo: Path) -> None:
    with Sandbox(repo, name="cleanup", backend="worktree"):
        pass
    listed = [line for line in _git(repo, "worktree", "list").stdout.splitlines()
              if line.strip()]
    assert len(listed) == 1, listed


def test_missing_source_raises_instead_of_running_in_place(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        Sandbox(tmp_path / "nope").prepare()
    res = run_isolated(tmp_path / "nope", [sys.executable, "-c", "print(1)"])
    assert res["ok"] is False
    assert "sandbox_failed" in str(res.get("error"))
    assert res["isolation"]["isolation_level"] == "failed"


def test_unsupported_backend_fails_instead_of_silent_auto(repo: Path) -> None:
    with pytest.raises(SandboxError, match="docker"):
        Sandbox(repo, backend="docker")


# ---- 两级选择：namespace 优先，不能跑才降级 ----

def test_auto_prefers_bwrap_when_probe_succeeds(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap", lambda *a, **k: (True, "ok"))
    with Sandbox(repo, name="prefer", backend="auto") as box:
        info = box.info()
        assert info["backend"] == "bwrap"
        assert info["isolation_level"] == "namespace"
        assert info["host_isolated"] is True
        assert info["degraded"] is False
        assert info["fallback_reason"] == ""


def test_bwrap_env_uses_inside_paths(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap", lambda *a, **k: (True, "ok"))
    monkeypatch.setenv("DATAHUB_ROOT", "/real/data")
    with Sandbox(repo, name="bwrap-env", backend="auto",
                 env_extra={"DATAHUB_ROOT": "{sandbox}/data"}) as box:
        env = box.env()
        assert env["HOME"] == "/sandbox/home"
        assert env["TMPDIR"] == "/sandbox/tmp"
        assert env["PYTHONPATH"] == "/sandbox/repo"
        assert env["DATAHUB_ROOT"] == "/sandbox/data"
        assert env["PYTHONNOUSERSITE"] == "1"


def test_bwrap_argv_hides_source_and_mounts_only_sandbox(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap", lambda *a, **k: (True, "ok"))
    with Sandbox(repo, name="argv", backend="auto") as box:
        argv = box._bwrap_argv([sys.executable, "-c", "pass"], "/sandbox/repo")
        assert "--unshare-all" in argv
        assert "--die-with-parent" in argv
        assert "--proc" in argv and "/proc" in argv
        assert "--tmpfs" in argv and "/tmp" in argv
        assert "--bind" in argv and str(box.root) in argv and "/sandbox" in argv
        assert str(repo) not in argv
        assert "--share-net" not in argv


def test_bwrap_network_option_is_explicit(repo: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap", lambda *a, **k: (True, "ok"))
    with Sandbox(repo, name="net", backend="auto", network=True) as box:
        argv = box._bwrap_argv([sys.executable, "-c", "pass"], "/sandbox/repo")
        assert "--share-net" in argv
        assert box.info()["network_isolated"] is False


def test_auto_falls_back_to_process_when_bwrap_unavailable(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap",
                        lambda *a, **k: (False, "bwrap not found"))
    with Sandbox(repo, name="fallback", backend="auto") as box:
        info = box.info()
        assert info["backend"] == "worktree"
        assert info["isolation_level"] == "process"
        assert info["host_isolated"] is False
        assert info["degraded"] is True
        assert "bwrap not found" in info["fallback_reason"]
        assert Path(box.env()["HOME"]).is_relative_to(box.root)


def test_strict_high_backend_fails_instead_of_falling_back(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap",
                        lambda *a, **k: (False, "unshare denied"))
    with pytest.raises(SandboxError, match="bwrap unavailable"):
        Sandbox(repo, backend="bwrap").prepare()
    with pytest.raises(SandboxError, match="bwrap unavailable"):
        Sandbox(repo, backend="auto", allow_degraded=False).prepare()


def test_probe_bwrap_reports_missing_binary(tmp_path: Path) -> None:
    ok, reason = probe_bwrap(str(tmp_path / "missing-bwrap"))
    assert ok is False
    assert "not found" in reason


# ---- 能力层：默认隔离、严格模式失败即失败 ----

def test_run_shard_isolated_by_default(repo: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap",
                        lambda *a, **k: (False, "no bwrap in test"))
    res = release_test.run_shard(_shard(repo))
    assert res["ok"] is True, res
    assert res["passed"] == 1
    assert res["sandbox"]["isolated"] is True
    assert res["sandbox"]["isolation_level"] == "process"
    assert res["sandbox"]["backend"] == "worktree"
    assert res["sandbox"]["degraded"] is True
    # 用例往 cwd 写的 artifact.txt 不能出现在真实仓
    assert not (repo / "artifact.txt").exists()
    assert not (repo / ".pytest_cache").exists()


def test_run_shard_strict_sandbox_failure_does_not_run_in_place(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap",
                        lambda *a, **k: (False, "no bwrap"))
    (repo / "release.gate.json").write_text(
        '{"sandbox": {"enabled": true, "allow_degraded": false}}', encoding="utf-8")
    res = release_test.run_shard(_shard(repo))
    assert res["ok"] is False
    assert "sandbox_failed" in res["error"]
    assert res["sandbox"]["backend"] == "failed"
    assert res["sandbox"]["isolation_level"] == "failed"
    assert res["sandbox"]["host_isolated"] is False
    assert not (repo / "artifact.txt").exists()


def test_run_shard_can_be_disabled_explicitly(repo: Path) -> None:
    res = release_test.run_shard({**_shard(repo), "sandbox": False})
    assert res["ok"] is True
    assert res["sandbox"]["isolated"] is False
    assert res["sandbox"]["isolation_level"] == "none"
    # 关掉隔离就是真原地跑：证明默认开启确实是隔离在起作用
    assert (repo / "artifact.txt").exists()


def test_repo_tests_run_isolated_by_default(repo: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap",
                        lambda *a, **k: (False, "no bwrap in test"))
    res = repo_tests.run({"repo_root": str(repo),
                          "cmd": [sys.executable, "-m", "pytest", "tests/test_writes.py", "-q"]})
    assert res["ok"] is True, res
    assert res["sandbox"]["isolated"] is True
    assert res["sandbox"]["isolation_level"] == "process"
    assert not (repo / "artifact.txt").exists()


def test_repo_tests_can_require_bwrap(repo: Path, fake_bwrap: Path) -> None:
    (repo / "release.gate.json").write_text(
        '{"sandbox": {"backend": "bwrap", "allow_degraded": false}}', encoding="utf-8")
    res = repo_tests.run({"repo_root": str(repo),
                          "cmd": [sys.executable, "-m", "pytest", "tests/test_writes.py", "-q"]})
    assert res["ok"] is True, res
    assert res["sandbox"]["backend"] == "bwrap"
    assert res["sandbox"]["isolation_level"] == "namespace"
    assert res["sandbox"]["host_isolated"] is True
    assert res["sandbox"]["degraded"] is False
    assert not (repo / "artifact.txt").exists()


def test_run_shard_uses_bwrap_when_required(repo: Path, fake_bwrap: Path) -> None:
    (repo / "release.gate.json").write_text(
        '{"sandbox": {"backend": "bwrap", "allow_degraded": false}}', encoding="utf-8")
    res = release_test.run_shard(_shard(repo))
    assert res["ok"] is True, res
    assert res["passed"] == 1
    assert res["sandbox"]["backend"] == "bwrap"
    assert res["sandbox"]["isolation_level"] == "namespace"
    assert res["sandbox"]["host_isolated"] is True
    assert res["sandbox"]["degraded"] is False
    assert not (repo / "artifact.txt").exists()


def test_concurrent_shards_get_separate_sandboxes(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "probe_bwrap",
                        lambda *a, **k: (False, "no bwrap in test"))

    def job(i: int) -> dict:
        return release_test.run_shard(_shard(repo, f"s{i}"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(job, [1, 2]))
    assert [r["ok"] for r in results] == [True, True], results
    roots = {r["sandbox"]["root"] for r in results}
    assert len(roots) == 2
    assert not (repo / "artifact.txt").exists()


def test_bwrap_isolates_filesystem_and_env(repo: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    ok, reason = probe_bwrap()
    if not ok:
        # 无 namespace 能力时也不能 skip：验证 auto 明确降级而不是假装宿主隔离。
        with Sandbox(repo, backend="auto") as box:
            info = box.info()
            assert info["isolation_level"] == "process"
            assert info["host_isolated"] is False
            assert info["degraded"] is True
            assert info["fallback_reason"]
        return
    monkeypatch.setenv("DATAHUB_ROOT", "/real/data")
    monkeypatch.setenv("MY_SECRET_TOKEN", "secret")
    host_inner_marker = Path("/tmp") / f"bwrap-inner-{uuid.uuid4().hex}"
    source_escape = repo / "escaped.txt"
    before = _git(repo, "status", "--porcelain").stdout
    script = "\n".join([
        "import os",
        "from pathlib import Path",
        "print('CWD=' + os.getcwd())",
        "print('HOME=' + os.environ.get('HOME', ''))",
        "print('TMPDIR=' + os.environ.get('TMPDIR', ''))",
        "print('DATA=' + os.environ.get('DATAHUB_ROOT', ''))",
        "print('SECRET=' + os.environ.get('MY_SECRET_TOKEN', ''))",
        f"Path({str(host_inner_marker)!r}).write_text('inner')",
        "try:",
        f"    Path({str(source_escape)!r}).write_text('escaped')",
        "except OSError as exc:",
        "    print('SOURCE_BLOCKED=' + type(exc).__name__)",
        "Path('local.txt').write_text('inside')",
    ])
    with Sandbox(repo, name="real-bwrap", backend="bwrap",
                 env_extra={"DATAHUB_ROOT": "{sandbox}/data"}) as box:
        proc = box.run([sys.executable, "-c", script])
        info = box.info()
        assert proc.returncode == 0, proc.stderr
        out = proc.stdout
        assert "CWD=/sandbox/repo" in out
        assert "HOME=/sandbox/home" in out
        assert "TMPDIR=/sandbox/tmp" in out
        assert "DATA=/sandbox/data" in out
        assert "SECRET=\n" in out
        assert "SOURCE_BLOCKED=" in out
        assert (box.path / "local.txt").read_text(encoding="utf-8") == "inside"
    assert not host_inner_marker.exists()
    assert not source_escape.exists()
    assert _git(repo, "status", "--porcelain").stdout == before
    assert info["backend"] == "bwrap"
    assert info["isolation_level"] == "namespace"
    assert info["network_isolated"] is True
    assert info["host_isolated"] is True
    assert info["degraded"] is False


# ---- 规则文件 ----

def test_rules_accept_sandbox_section(repo: Path) -> None:
    (repo / "release.gate.json").write_text(
        '{"sandbox": {"enabled": true, "copy": "copy", "backend": "auto",'
        ' "allow_degraded": false, "network": true,'
        ' "env": {"DATAHUB_ROOT": "{sandbox}/data"}}}', encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"] is None
    assert rules["sandbox"]["copy"] == "copy"
    assert rules["sandbox"]["allow_degraded"] is False
    assert rules["sandbox"]["network"] is True


def test_rules_reject_broken_sandbox_section(repo: Path) -> None:
    (repo / "release.gate.json").write_text('{"sandbox": {"enabled": "yes"}}',
                                            encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"] and "sandbox" in rules["error"]


def test_rules_reject_bad_sandbox_flags(repo: Path) -> None:
    (repo / "release.gate.json").write_text(
        '{"sandbox": {"allow_degraded": "no", "network": "yes"}}', encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"]
    assert "allow_degraded" in rules["error"]
    assert "network" in rules["error"]


def test_rules_reject_container_backend_until_implemented(repo: Path) -> None:
    (repo / "release.gate.json").write_text('{"sandbox": {"backend": "docker"}}',
                                            encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"] and "backend" in rules["error"]


def test_report_surfaces_sandbox_summary(repo: Path, tmp_path: Path) -> None:
    shards = [{
        "shard": "s1", "files": ["tests/test_ok.py"], "ok": True,
        "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "duration_s": 0.1,
        "sandbox": {"isolation_level": "namespace", "host_isolated": True,
                    "degraded": False, "root": "/tmp/secret"},
    }]
    out = release_test.report({
        "repo_root": str(repo), "shards": shards, "expected_shards": 1,
        "out_dir": str(tmp_path / "report"), "stage": "release",
    })
    assert out["sandbox"] == {
        "levels": ["namespace"], "all_host_isolated": True, "any_degraded": False}
    md = Path(out["report_md"]).read_text(encoding="utf-8")
    assert "隔离：namespace" in md
    assert "/tmp/secret" not in md


def test_report_distinguishes_sandbox_failure_from_none(repo: Path,
                                                        tmp_path: Path) -> None:
    shards = [{
        "shard": "s1", "files": ["tests/test_ok.py"], "ok": False,
        "passed": 0, "failed": 0, "errors": 1, "skipped": 0, "duration_s": 0.0,
        "sandbox": {
            "backend": "failed", "isolation_level": "failed",
            "host_isolated": False, "degraded": False,
            "fallback_reason": "bwrap unavailable",
        },
    }]
    out = release_test.report({
        "repo_root": str(repo), "shards": shards, "expected_shards": 1,
        "out_dir": str(tmp_path / "failed"), "stage": "release",
    })
    assert out["sandbox"]["levels"] == ["failed"]
    assert out["sandbox"]["all_host_isolated"] is False
    md = Path(out["report_md"]).read_text(encoding="utf-8")
    assert "隔离：failed" in md
