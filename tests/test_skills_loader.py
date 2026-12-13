"""技能适配层与受限拉取：映射、门控、角色白名单、拉取不自动挂载。"""
import os
import subprocess

import pytest

from multi_agent import skills_loader as SL


SKILL = """---
name: log-search
description: 按关键字搜日志
tags: log, grep
tools: grep, ssh, web_search
---

# 用法
用 `grep` 搜日志，必要时 `ssh` 到远端。
"""


@pytest.fixture()
def root(tmp_path):
    d = tmp_path / "skills" / "log-search"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL, encoding="utf-8")
    os.environ["MULTI_AGENT_SKILLS_ROOT"] = str(tmp_path / "skills")
    yield tmp_path / "skills"
    os.environ.pop("MULTI_AGENT_SKILLS_ROOT", None)


def test_scan_maps_tools_and_flags_unmapped(root):
    out = SL.scan()
    it = out["items"][0]
    assert it["name"] == "log-search"
    assert {m["tool"] for m in it["mapped"]} == {"grep", "ssh"}
    assert "web_search" in it["reasons"][0]          # 未映射 → 报出来
    assert it["ok"] is False


def test_scan_filters_by_role_allowlist(root):
    out = SL.scan(role_allow=["shell"])
    it = out["items"][0]
    assert any("白名单" in r or "未映射" in r for r in it["reasons"])


def test_missing_env_gate_marks_unavailable(root):
    d = root / "needs-token"
    d.mkdir()
    (d / "SKILL.md").write_text(
        "---\nname: needs-token\ntools: grep\nrequires:\n  env: NO_SUCH_ENV_XYZ\n---\n正文\n",
        encoding="utf-8")
    out = SL.scan()
    item = next(i for i in out["items"] if i["name"] == "needs-token")
    assert item["ok"] is False
    assert any("env:" in r for r in item["reasons"])


def test_fetch_rejected_when_no_source_allowlist(root):
    os.environ.pop("MULTI_AGENT_SKILL_SOURCES", None)
    r = SL.fetch("https://github.com/someone/skill")
    assert r["ok"] is False and "白名单" in r["error"]


def test_fetch_rejected_when_source_not_matching(root, tmp_path):
    os.environ["MULTI_AGENT_SKILL_SOURCES"] = "https://github.com/baizhiwei9/"
    try:
        r = SL.fetch("https://github.com/evil/skill")
        assert r["ok"] is False
    finally:
        os.environ.pop("MULTI_AGENT_SKILL_SOURCES", None)


def test_fetch_clones_from_allowed_local_source_without_mounting(root, tmp_path):
    src = tmp_path / "src-skill-repo"
    src.mkdir()
    (src / "SKILL.md").write_text(SKILL, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "-C", str(src), "add", "."], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "-C", str(src), "commit", "-qm", "init"], check=True)
    os.environ["MULTI_AGENT_SKILL_SOURCES"] = str(tmp_path)
    try:
        r = SL.fetch(str(src), dest="fetched")
        assert r["ok"], r
        assert r["pending_review"] is True
        assert (root / "_incoming" / "fetched").is_dir()
        # 未挂载：根目录下不应出现 fetched 这个技能
        assert not (root / "fetched").exists()
    finally:
        os.environ.pop("MULTI_AGENT_SKILL_SOURCES", None)


def test_fetch_copies_local_dir(root, tmp_path):
    src = tmp_path / "hub-src" / "demo-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(SKILL, encoding="utf-8")
    os.environ["MULTI_AGENT_SKILL_SOURCES"] = str(tmp_path / "hub-src")
    try:
        r = SL.fetch(str(src), dest="demo")
        assert r["ok"] and r["how"] == "local-dir"
        assert (root / "_incoming" / "demo" / "SKILL.md").is_file()
        assert r["pending_review"] is True
    finally:
        os.environ.pop("MULTI_AGENT_SKILL_SOURCES", None)


def test_fetch_zip_blocks_path_traversal(root, tmp_path):
    import zipfile

    z = tmp_path / "pack.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("../evil.txt", "pwn")
        f.writestr("ok-skill/SKILL.md", SKILL)
    os.environ["MULTI_AGENT_SKILL_SOURCES"] = str(tmp_path)
    try:
        r = SL.fetch(str(z), dest="zipped")
        assert r["ok"] and r["how"] == "archive"
        assert not (root / "_incoming" / "evil.txt").exists()      # 穿越被挡
        assert (root / "_incoming" / "zipped" / "ok-skill" / "SKILL.md").is_file()
    finally:
        os.environ.pop("MULTI_AGENT_SKILL_SOURCES", None)


def test_fetch_archive_over_url(root, tmp_path):
    """走 http(s) 下载分支：用 file:// 代替远端，验证下载 + 解压 + 定位技能根。"""
    import zipfile
    from pathlib import Path

    z = tmp_path / "remote.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("solo/SKILL.md", SKILL)
    os.environ["MULTI_AGENT_SKILL_SOURCES"] = "file://"
    try:
        r = SL.fetch(f"file://{z}", dest="from-url")
        assert r["ok"] and r["how"] == "archive", r
        assert (Path(r["skill_root"]) / "SKILL.md").is_file()
    finally:
        os.environ.pop("MULTI_AGENT_SKILL_SOURCES", None)