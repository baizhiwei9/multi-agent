"""沙箱隔离回归：每个 tester 任务一份代码副本 + 最小环境 + 临时 HOME，跑完不污染源仓。"""
from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from multi_agent.integrations import release_test, repo_tests
from multi_agent.integrations.sandbox import Sandbox, SandboxError, run_isolated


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


# ---- 沙箱本体 ----

def test_sandbox_write_does_not_touch_source(repo: Path) -> None:
    before = _git(repo, "status", "--porcelain").stdout
    with Sandbox(repo, name="unit") as box:
        (box.path / "junk.txt").write_text("x", encoding="utf-8")
        assert (box.path / "junk.txt").is_file()
        assert not (repo / "junk.txt").exists()
        root = box.root
    assert root is not None and not root.exists()
    assert _git(repo, "status", "--porcelain").stdout == before


def test_env_is_whitelisted_and_home_inside(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATAHUB_ROOT", "/real/data")
    monkeypatch.setenv("MY_SECRET_TOKEN", "secret")
    with Sandbox(repo, name="env") as box:
        env = box.env()
        assert "DATAHUB_ROOT" not in env
        assert "MY_SECRET_TOKEN" not in env
        assert Path(env["HOME"]).is_relative_to(box.root)
        assert Path(env["TMPDIR"]).is_relative_to(box.root)
        assert env["PYTHONPATH"] == str(box.path)
        assert env["PYTHONNOUSERSITE"] == "1"


def test_env_extra_expands_sandbox_placeholder(repo: Path) -> None:
    with Sandbox(repo, env_extra={"DATAHUB_ROOT": "{sandbox}/data"}) as box:
        assert box.env()["DATAHUB_ROOT"] == str(box.root / "data")


def test_dirty_workspace_visible_and_untouched(repo: Path) -> None:
    target = repo / "tests" / "test_ok.py"
    target.write_text("def test_ok():\n    assert True  # dirty\n", encoding="utf-8")
    with Sandbox(repo, name="dirty") as box:
        assert "dirty" in (box.path / "tests" / "test_ok.py").read_text(encoding="utf-8")
        assert box.info()["dirty"] is True
    # git stash create 只造临时 commit，不改工作区
    assert "dirty" in target.read_text(encoding="utf-8")


def test_untracked_files_are_copied(repo: Path) -> None:
    (repo / "extra.txt").write_text("u", encoding="utf-8")
    with Sandbox(repo, name="untracked") as box:
        assert (box.path / "extra.txt").read_text(encoding="utf-8") == "u"


def test_close_removes_worktree_registration(repo: Path) -> None:
    with Sandbox(repo, name="cleanup"):
        pass
    listed = [line for line in _git(repo, "worktree", "list").stdout.splitlines() if line.strip()]
    assert len(listed) == 1, listed


def test_missing_source_raises_instead_of_running_in_place(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        Sandbox(tmp_path / "nope").prepare()
    res = run_isolated(tmp_path / "nope", [sys.executable, "-c", "print(1)"])
    assert res["ok"] is False
    assert "sandbox_failed" in str(res.get("error"))


# ---- 能力层：默认每个任务都隔离 ----

def test_run_shard_isolated_by_default(repo: Path) -> None:
    res = release_test.run_shard(_shard(repo))
    assert res["ok"] is True, res
    assert res["passed"] == 1
    assert res["sandbox"]["isolated"] is True
    assert res["sandbox"]["backend"] == "worktree"
    # 用例往 cwd 写的 artifact.txt 不能出现在真实仓
    assert not (repo / "artifact.txt").exists()
    assert not (repo / ".pytest_cache").exists()


def test_run_shard_can_be_disabled_explicitly(repo: Path) -> None:
    res = release_test.run_shard({**_shard(repo), "sandbox": False})
    assert res["ok"] is True
    assert res["sandbox"]["isolated"] is False
    # 关掉隔离就是真原地跑：证明默认开启确实是隔离在起作用
    assert (repo / "artifact.txt").exists()


def test_repo_tests_run_isolated_by_default(repo: Path) -> None:
    res = repo_tests.run({"repo_root": str(repo),
                          "cmd": [sys.executable, "-m", "pytest", "tests/test_writes.py", "-q"]})
    assert res["ok"] is True, res
    assert res["sandbox"]["isolated"] is True
    assert not (repo / "artifact.txt").exists()


def test_concurrent_shards_get_separate_sandboxes(repo: Path) -> None:
    def job(i: int) -> dict:
        return release_test.run_shard(_shard(repo, f"s{i}"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(job, [1, 2]))
    assert [r["ok"] for r in results] == [True, True], results
    roots = {r["sandbox"]["root"] for r in results}
    assert len(roots) == 2
    assert not (repo / "artifact.txt").exists()


# ---- 规则文件 ----

def test_rules_accept_sandbox_section(repo: Path) -> None:
    (repo / "release.gate.json").write_text(
        '{"sandbox": {"enabled": true, "copy": "copy",'
        ' "env": {"DATAHUB_ROOT": "{sandbox}/data"}}}', encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"] is None
    assert rules["sandbox"]["copy"] == "copy"


def test_rules_reject_broken_sandbox_section(repo: Path) -> None:
    (repo / "release.gate.json").write_text('{"sandbox": {"enabled": "yes"}}',
                                            encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"] and "sandbox" in rules["error"]


def test_rules_reject_container_backend_until_implemented(repo: Path) -> None:
    (repo / "release.gate.json").write_text('{"sandbox": {"backend": "docker"}}',
                                            encoding="utf-8")
    rules = release_test.load_rules(repo)
    assert rules["error"] and "backend" in rules["error"]