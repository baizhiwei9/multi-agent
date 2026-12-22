"""测试闸门的三态证据裁决：pass/fail/empty 映射到 VERIFIED/NOT VERIFIED/INCONCLUSIVE。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations import release_test as rt  # noqa: E402


def test_release_test_maps_to_three_states(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    shard = {"shard": "s1", "files": ["test_ok.py"], "ok": True, "passed": 1,
             "failed": 0, "errors": 0, "skipped": 0, "duration_s": 0.1}
    out = rt.report({"repo_root": str(repo), "shards": [shard], "stage": "release",
                     "out_dir": str(tmp_path / "out")})
    assert out["verdict"] == "pass" and out["evidence_state"] == "VERIFIED"

    empty = rt.report({"repo_root": str(repo), "shards": [], "stage": "release",
                       "out_dir": str(tmp_path / "out2")})
    assert empty["verdict"] == "empty" and empty["evidence_state"] == "INCONCLUSIVE"


def test_failed_shard_is_not_verified(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "test_bad.py").write_text("def test_bad():\n    assert False\n", encoding="utf-8")
    shard = {"shard": "s1", "files": ["test_bad.py"], "ok": False, "passed": 0,
             "failed": 1, "errors": 0, "skipped": 0, "duration_s": 0.1}
    out = rt.report({"repo_root": str(repo), "shards": [shard], "stage": "release",
                     "out_dir": str(tmp_path / "out")})
    assert out["verdict"] == "fail" and out["evidence_state"] == "NOT VERIFIED"