"""结构红线与注释审计：文件跨 1000 行、分支堆积、薄包装、抑制器、辩解注释。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations.code_review import FileDiff, Hunk, _check_file  # noqa: E402


def _fd(path: str, lines: list[str]) -> FileDiff:
    fd = FileDiff(path=path, status="M", additions=len(lines))
    fd.hunks = [Hunk(0, 0, 1, len(lines), ["+" + l for l in lines])]
    return fd


def test_file_crosses_1000_lines(tmp_path):
    (tmp_path / "big.py").write_text("\n".join(["x = 1"] * 1001) + "\n", encoding="utf-8")
    fd = _fd("big.py", ["y = 2"])
    fd.additions, fd.deletions = 1, 0
    codes = [f["code"] for f in _check_file(fd, tmp_path, [])]
    assert "file_crosses_1000" in codes


def test_branch_pileup_without_new_function(tmp_path):
    (tmp_path / "a.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
    fd = _fd("a.py", ["    if x == 1:", "        return 1", "    elif x == 2:",
                      "        return 2", "    else:", "        return 3"])
    assert "branch_pileup" in [f["code"] for f in _check_file(fd, tmp_path, [])]


def test_thin_wrapper_is_flagged(tmp_path):
    (tmp_path / "a.py").write_text("def f(x):\n    return g(x)\n", encoding="utf-8")
    fd = _fd("a.py", ["def f2(x):", "    return g(x)"])
    assert "thin_wrapper" in [f["code"] for f in _check_file(fd, tmp_path, [])]


def test_unrelated_ifs_are_not_branch_pileup(tmp_path):
    """if/else 与另一个 if 不相干，不能当成三路特例堆积。"""
    (tmp_path / "a.py").write_text("x = 0\n", encoding="utf-8")
    fd = _fd("a.py", ["if a:", "    x = 1", "else:", "    x = 2", "if b:", "    x = 3"])
    assert "branch_pileup" not in [f["code"] for f in _check_file(fd, tmp_path, [])]


def test_suppression_inside_string_or_doc_is_not_flagged(tmp_path):
    """规则定义/文档里的字面量不是注释，不能报。"""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    fd = _fd("a.py", ['PATTERN = re.compile(r"# noqa")'])
    assert "suppression_no_reason" not in [f["code"] for f in _check_file(fd, tmp_path, [])]

    (tmp_path / "a.md").write_text("- 说明\n", encoding="utf-8")
    md = _fd("a.md", ["- `# noqa` / `eslint-disable` 没写理由"])
    assert "suppression_no_reason" not in [f["code"] for f in _check_file(md, tmp_path, [])]


def test_suppression_without_code_is_flagged(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    fd = _fd("a.py", ["x = 1  # noqa"])
    assert "suppression_no_reason" in [f["code"] for f in _check_file(fd, tmp_path, [])]


def test_suppression_with_code_or_license_is_whitelisted(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    ok = _fd("a.py", ["x = 1  # noqa: E501", "# Copyright 2026 ACME"])
    assert [f["code"] for f in _check_file(ok, tmp_path, [])].count(
        "suppression_no_reason") == 0


def test_long_justification_is_info(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    text = "# " + "important do not remove " + "因为这里很容易改坏所以先这样放着" * 5
    fd = _fd("a.py", [text])
    found = [f for f in _check_file(fd, tmp_path, []) if f["code"] == "long_justification"]
    assert found and found[0]["severity"] == "info"