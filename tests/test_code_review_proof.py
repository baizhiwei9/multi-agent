"""语义评审的证据门槛：proof 三态 + review 层接线。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations.code_review import proof_gate, review  # noqa: E402


def test_proof_missing_is_dropped():
    out = {"path": "a.py", "code": "x", "origin": "llm"}
    kept, dropped, unverified = proof_gate([out])
    assert kept == [] and dropped[0]["drop_reason"] == "no_proof"


def test_proof_present_but_not_rerun_is_soft():
    f = {"path": "a.py", "code": "x", "origin": "llm",
         "proof": {"command": "true", "output": "ok"}}
    kept, dropped, unverified = proof_gate([f])
    assert kept == [] and dropped == [] and len(unverified) == 1


def test_proof_rerun_hit_is_verified(tmp_path):
    f = {"path": "a.py", "code": "x", "origin": "llm",
         "proof": {"command": 'python -c "print(\'boom\')"', "output": "boom"}}
    kept, dropped, unverified = proof_gate([f], tmp_path, rerun=True)
    assert len(kept) == 1 and kept[0]["proof"]["verified"] is True
    assert dropped == [] and unverified == []


def test_proof_rerun_miss_is_dropped(tmp_path):
    f = {"path": "a.py", "code": "x", "origin": "llm",
         "proof": {"command": 'python -c "print(\'other\')"', "output": "boom"}}
    kept, dropped, _ = proof_gate([f], tmp_path, rerun=True)
    assert kept == [] and dropped[0]["drop_reason"] == "not_reproduced"


def test_llm_finding_without_proof_never_sets_verdict(tmp_path):
    import subprocess
    git = ["git", "-C", str(tmp_path)]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["-c", "user.email=t@t", "-c", "user.name=t",
                          "commit", "--allow-empty", "-q", "-m", "base"], check=True)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(git + ["add", "a.py"], check=True)
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")

    def llm(_group, _diffs):
        return [{"path": "a.py", "code": "guess", "severity": "error",
                 "message": "我怀疑这里有问题", "existing_code": "x = 2"}]

    out = review({"repo_root": str(tmp_path), "llm_review": llm})
    assert out["verdict"] == "pass", "无 proof 的语义结论不能把闸门拉红"
    assert any(f.get("drop_reason") == "no_proof" for f in out["dropped"])
    assert out["stats"]["proof"]["dropped"] == 1