"""code_review 的最小验收：分组切片、锚定、CLI print 降级、空输入不造空组。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations.code_review import (FileDiff, Hunk, _check_file,  # noqa: E402
                                                anchor, group_files, review)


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
    (tmp_path / ".git").mkdir()          # 不是真仓库：collect 应降级成"无变更"，不抛异常
    out = review({"repo_root": str(tmp_path)})
    assert out["ok"] is True and out["stats"]["files"] == 0
    assert any("没有变更" in n for n in out["notes"])