"""code_review 的最小验收：分组切片、锚定、CLI print 降级、空输入不造空组。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations.code_review import (FileDiff, Hunk, _check_file,  # noqa: E402
                                                anchor, group_files, merge_into_audit,
                                                merge_review, plan_review, resolve_rule,
                                                review)
from multi_agent.integrations import repo_tests  # noqa: E402


def _fd(path: str, lines: list[str]) -> FileDiff:
    fd = FileDiff(path=path, status="M", additions=len(lines))
    fd.hunks = [Hunk(0, 0, 1, len(lines), ["+" + l for l in lines])]
    return fd


def test_grouping_splits_large_bucket_into_chunks():
    files = [_fd(f"pkg/mod{i}.py", ["x = 1"]) for i in range(23)] + [_fd("docs/a.md", ["# a"])]
    groups = group_files(files)
    assert groups, "不能把 24 个文件丢成 0 组"
    assert all(len(g["files"]) <= 10 for g in groups), "单组不能超过 10 个文件"
    flat = [p for g in groups for p in g["files"]]
    assert sorted(flat) == sorted(f.path for f in files), "每个文件必须只出现在一个组里"


def test_empty_input_makes_no_group():
    assert group_files([]) == []


def test_malformed_model_grouping_falls_back():
    files = [_fd(f"pkg/mod{i}.py", ["x = 1"]) for i in range(4)]
    groups = group_files(files, lambda _files: ["not-a-dict"])
    assert groups and all("已回退" in g["reason"] for g in groups)


def test_cli_print_downgraded_but_business_print_stays_warn(tmp_path):
    root = tmp_path
    (root / "scripts").mkdir()
    (root / "pkg").mkdir()
    (root / "scripts" / "tool.py").write_text('print("cli")\n', encoding="utf-8")
    (root / "pkg" / "logic.py").write_text('print("business")\n', encoding="utf-8")

    cli = _check_file(_fd("scripts/tool.py", ['print("cli")']), root, [])
    biz = _check_file(_fd("pkg/logic.py", ['print("business")']), root, [])
    assert [f["severity"] for f in cli if f["code"] == "debug_print"] == ["info"]
    assert [f["severity"] for f in biz if f["code"] == "debug_print"] == ["warn"]


def test_anchor_finds_line_in_diff(tmp_path):
    fd = _fd("server/api.py", ["def ping():", '    return "ok"'])
    found = anchor({"path": "server/api.py", "existing_code": 'return "ok"'}, fd, tmp_path)
    assert found["start_line"] == 2 and found["anchor"].startswith(("new_side", "diff"))


def test_clean_repo_reports_no_change(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    out = review({"repo_root": str(tmp_path)})
    assert out["ok"] is True and out["stats"]["files"] == 0
    assert any("没有变更" in n for n in out["notes"])


def test_fake_git_dir_is_not_a_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    out = review({"repo_root": str(tmp_path)})
    assert out["ok"] is False and out["verdict"] == "fail"
    assert out["error"] == "not_a_git_repo"


def test_missing_repo_root_is_not_cwd(tmp_path):
    out = review({"repo_root": ""})
    assert out["ok"] is False and out["error"] == "no_repo_root"
    planned = plan_review({})
    assert planned["ok"] is False and planned["error"] == "no_repo_root"
    tests = repo_tests.run({"repo_root": "", "cmd": ["true"]})
    assert tests["ok"] is False and tests["error"] == "no_repo_root"


def test_plan_review_non_git_repo_fails(tmp_path):
    out = plan_review({"repo_root": str(tmp_path)})
    assert out["ok"] is False and out["error"] == "not_a_git_repo"


def test_merge_review_marks_failed_and_missing_groups_incomplete():
    plan = {"ok": True, "groups": [{"id": "g1"}, {"id": "g2"}]}
    out = merge_review({
        "plan": plan,
        "groups": [
            {"group_id": "g1", "ok": True, "findings": [], "counts": {}},
            {"group_id": "g2", "ok": False, "error": "diff_changed"},
        ],
    })
    assert out["verdict"] == "suspect" and out["complete"] is False
    assert out["failed_groups"] == ["g2"]
    assert any(f["code"] == "review_incomplete" for f in out["findings"])

    missing = merge_review({
        "plan": plan,
        "groups": [{"group_id": "g1", "ok": True, "findings": []}],
    })
    assert missing["verdict"] == "suspect"
    assert missing["missing_groups"] == ["g2"]


def test_merge_into_audit_keeps_soft_findings_out_of_verdict():
    audit = {
        "verdict": "pass", "severity": "info",
        "counts": {"error": 0, "warn": 0, "info": 0, "soft": 1},
        "findings": [{"code": "soft_warn", "severity": "warn", "message": "x",
                      "where": "report", "soft": True, "evidence": {}}],
    }
    code = {"ok": True, "verdict": "pass",
            "findings": [{"code": "review_warn", "severity": "warn",
                          "message": "y", "where": "a.py:1", "evidence": {}}]}
    out = merge_into_audit(audit, code)
    assert out["verdict"] == "suspect" and out["severity"] == "warn"
    assert out["counts"] == {"error": 0, "warn": 1, "info": 0, "soft": 1}

    only_soft = merge_into_audit(audit, {"ok": True, "verdict": "pass", "findings": []})
    assert only_soft["verdict"] == "pass" and only_soft["counts"]["soft"] == 1


def test_resolve_rule_merges_only_builtin_layer():
    layers = [
        {"name": "team", "rules": [{"path": "pkg/*.py", "rule": "TEAM",
                                    "merge_builtin": True}]},
        {"name": "builtin", "rules": [{"path": "other/*.py", "rule": "BUILTIN"}]},
    ]
    out = resolve_rule("pkg/a.py", layers)
    assert out["layer"] == "team" and out["rule"] == "TEAM"
