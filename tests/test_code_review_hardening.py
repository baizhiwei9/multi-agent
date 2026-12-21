"""回归：code_review 闸门绕过 / release_test 参数注入 / timeout 凭据脱敏。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations import code_review as cr  # noqa: E402
from multi_agent.integrations import claude_subagents as cs  # noqa: E402
from multi_agent.integrations import release_test as rt  # noqa: E402


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return repo


def test_range_bad_ref_rejected_without_option_injection(tmp_path):
    repo = _git_repo(tmp_path)
    pwned = tmp_path / "pwned"
    out = cr.review({"repo_root": str(repo), "mode": "range",
                     "base": f"--output={pwned}", "head": "HEAD"})
    assert out["ok"] is False and out["verdict"] == "fail"
    assert out["error"] == "bad_ref"
    assert not pwned.exists()


def test_range_missing_base_fails_hard(tmp_path):
    repo = _git_repo(tmp_path)
    out = cr.review({"repo_root": str(repo), "mode": "range"})
    assert out["ok"] is False and out["verdict"] == "fail"
    assert out["error"] == "missing_base"


def test_commit_bad_ref_fails_hard(tmp_path):
    repo = _git_repo(tmp_path)
    out = cr.review({"repo_root": str(repo), "mode": "commit", "base": "no-such-ref"})
    assert out["ok"] is False and out["verdict"] == "fail"
    assert out["error"] == "bad_ref"


def test_merge_review_requires_plan_and_unique_ids():
    empty = cr.merge_review({})
    assert empty["complete"] is False and empty["verdict"] == "suspect"
    assert any(f["code"] == "review_incomplete" for f in empty["findings"])

    duplicate = cr.merge_review({
        "plan": {"ok": True, "groups": [{"id": "g1"}, {"id": "g1"}]},
        "groups": [{"group_id": "g1", "ok": True, "findings": []},
                   {"group_id": "g1", "ok": True, "findings": []}],
    })
    assert duplicate["complete"] is False and duplicate["verdict"] == "suspect"


def test_merge_into_audit_propagates_review_failure():
    audit = {"verdict": "pass", "severity": "info",
             "counts": {"error": 0, "warn": 0, "info": 0, "soft": 0},
             "findings": []}
    out = cr.merge_into_audit(audit, {"ok": False, "error": "diff_changed",
                                      "findings": []})
    assert out["verdict"] == "fail" and out["counts"]["error"] == 1
    assert any(f["code"] == "review_failed" for f in out["findings"])


def test_cli_exit_nonzero_on_suspect(tmp_path):
    repo = _git_repo(tmp_path)
    (repo / "a.py").write_text("print('debug')\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "multi_agent.integrations.code_review",
         "--repo", str(repo), "--json"],
        capture_output=True, text=True,
        env={**__import__("os").environ,
             "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    assert proc.returncode != 0


def test_release_test_rejects_option_like_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    for bad in (["-k", "test_smoke"], ["--maxfail=0"], ["test_ok.py", "-p"]):
        out = rt.run_shard({"repo_root": str(repo), "files": bad})
        assert out["ok"] is False and out["error"] == "bad_files", bad


def test_release_test_exit5_is_empty_not_failure(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "test_empty.py").write_text("X = 1\n", encoding="utf-8")
    shard = rt.run_shard({"repo_root": str(repo), "files": ["test_empty.py"],
                          "shard_id": "s1", "timeout_s": 60})
    assert shard["ok"] is True and shard["no_tests"] is True
    pre = rt.report({"repo_root": str(repo), "shards": [shard], "expected_shards": 1,
                     "out_dir": str(tmp_path / "pre"), "stage": "pre_push"})
    rel = rt.report({"repo_root": str(repo), "shards": [shard], "expected_shards": 1,
                     "out_dir": str(tmp_path / "rel"), "stage": "release"})
    assert pre["verdict"] == "empty" and pre["ok"] is True
    assert rel["verdict"] == "empty" and rel["ok"] is False


def test_release_test_report_duplicate_shard_receipts_rejected(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shard = {"ok": True, "shard": "s1", "files": ["test_a.py"], "passed": 1,
             "failed": 0, "errors": 0, "skipped": 0, "duration_s": 0.1,
             "failures": []}
    out = rt.report({"repo_root": str(repo), "shards": [shard, dict(shard)],
                     "expected_shards": 1, "out_dir": str(tmp_path / "dup"),
                     "stage": "release"})
    assert out["ok"] is False and out["invalid_shards"] == 1


def test_redact_cmd_hides_mcp_config():
    cmd = cs._redact_cmd(["claude", "-p", "--mcp-config", '{"env":{"TOKEN":"secret"}}',
                          "--mcp-config={\"x\":1}"])
    joined = " ".join(cmd)
    assert "secret" not in joined and '{"x":1}' not in joined
    assert "--mcp-config=<redacted>" in cmd


def test_timeout_does_not_leak_mcp_config(tmp_path, monkeypatch):
    runner = cs.ClaudeSubagentRunner(
        command="claude", mcp_config={"mcpServers": {"x": {"env": {"token": "secret"}}}})
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(a[0], k.get("timeout"))
    monkeypatch.setattr(cs.subprocess, "run", boom)
    out = runner.run("general-purpose", "do something", timeout_s=0.2)
    assert out["error"] == "timeout"
    assert "secret" not in " ".join(out["cmd"])

def test_merge_review_rejects_malformed_plan_shapes():
    for plan in ({}, {"ok": True}, {"ok": True, "groups": "g1"},
                 {"ok": True, "groups": [{"id": "g1"}, {}]}):
        out = cr.merge_review({"plan": plan, "groups": []})
        assert out["complete"] is False and out["verdict"] == "suspect", plan
        assert any(f["code"] == "review_incomplete" for f in out["findings"])

    empty = cr.merge_review({"plan": {"ok": True, "groups": []}, "groups": []})
    assert empty["complete"] is True and empty["verdict"] == "pass"


def test_merge_review_rejects_unexpected_group_results():
    out = cr.merge_review({
        "plan": {"ok": True, "groups": [{"id": "g1"}]},
        "groups": [{"group_id": "g1", "ok": True, "findings": []},
                   {"group_id": "g2", "ok": True, "findings": []}],
    })
    assert out["complete"] is False and out["verdict"] == "suspect"
    assert out["unexpected_groups"] == ["g2"]


def test_group_files_auto_ids_do_not_collide_with_model_ids():
    files = [cr.FileDiff(path=f"f{i}.py", additions=10) for i in range(4)]
    groups = cr.group_files(files, lambda _files: [
        {"files": ["f0.py", "f1.py"], "reason": "a"},
        {"files": ["f2.py", "f3.py"], "reason": "b", "id": "g1"},
    ])
    ids = [g["id"] for g in groups]
    assert len(ids) == len(set(ids)) and set(ids) == {"g1", "g2"}


def test_release_test_report_unhashable_shard_id_is_invalid(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shard = {"ok": True, "shard": {"bad": 1}, "files": ["test_a.py"], "passed": 1,
             "failed": 0, "errors": 0, "skipped": 0, "duration_s": 0.1,
             "failures": []}
    out = rt.report({"repo_root": str(repo), "shards": [shard],
                     "expected_shards": 1, "out_dir": str(tmp_path / "bad-shard"),
                     "stage": "release"})
    assert out["ok"] is False and out["invalid_shards"] == 1
