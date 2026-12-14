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


def _make_skill(path):
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(SKILL, encoding="utf-8")
    return path


def test_fetch_dest_must_stay_single_component(root, tmp_path, monkeypatch):
    src = _make_skill(tmp_path / "src-dest")
    monkeypatch.setenv("MULTI_AGENT_SKILL_SOURCES", str(tmp_path))
    for dest in ("../escape", "nested/name", ".."):
        r = SL.fetch(str(src), dest=dest)
        assert r["ok"] is False and "dest" in r["error"], dest
    assert not (root.parent / "escape").exists()


def test_source_prefix_does_not_allow_sibling_bypass(root, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    evil = _make_skill(tmp_path / "allowed-evil")
    monkeypatch.setenv("MULTI_AGENT_SKILL_SOURCES", str(allowed))
    r = SL.fetch(str(evil), dest="evil")
    assert r["ok"] is False and "白名单" in r["error"]
    assert not (root / "_incoming" / "evil").exists()


def test_fetch_archive_member_cap(root, tmp_path, monkeypatch):
    import zipfile

    z = tmp_path / "bomb.zip"
    with zipfile.ZipFile(z, "w") as f:
        for i in range(6):
            f.writestr(f"pack/file{i}.txt", "x")
        f.writestr("pack/SKILL.md", SKILL)
    monkeypatch.setenv("MULTI_AGENT_SKILL_SOURCES", str(tmp_path))
    monkeypatch.setenv("MULTI_AGENT_FETCH_MAX_MEMBERS", "2")
    r = SL.fetch(str(z), dest="bomb")
    assert r["ok"] is False and "成员数" in r["error"]
    assert not (root / "_incoming" / "bomb").exists()


def test_fetch_download_size_cap(root, tmp_path, monkeypatch):
    import zipfile

    z = tmp_path / "big.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("solo/SKILL.md", SKILL)
        f.writestr("solo/blob.bin", "x" * 4096)
    monkeypatch.setenv("MULTI_AGENT_SKILL_SOURCES", "file://")
    monkeypatch.setenv("MULTI_AGENT_FETCH_MAX_BYTES", "64")
    r = SL.fetch(f"file://{z}", dest="big")
    assert r["ok"] is False and "上限" in r["error"]
    assert not (root / "_incoming" / "big").exists()


def test_fetch_archive_symlink_member_skipped(root, tmp_path, monkeypatch):
    import zipfile

    z = tmp_path / "link.zip"
    with zipfile.ZipFile(z, "w") as f:
        link = zipfile.ZipInfo("solo/link")
        link.external_attr = 0o120777 << 16
        f.writestr(link, "/etc/passwd")
        f.writestr("solo/SKILL.md", SKILL)
    monkeypatch.setenv("MULTI_AGENT_SKILL_SOURCES", str(tmp_path))
    r = SL.fetch(str(z), dest="linky")
    assert r["ok"], r
    assert not (root / "_incoming" / "linky" / "solo" / "link").exists()


def test_fetch_local_dir_skips_symlinks(root, tmp_path, monkeypatch):
    src = _make_skill(tmp_path / "src-links")
    try:
        (src / "leak").symlink_to("/etc/passwd")
    except OSError:
        pytest.skip("当前平台不允许创建软链接")
    monkeypatch.setenv("MULTI_AGENT_SKILL_SOURCES", str(tmp_path))
    r = SL.fetch(str(src), dest="linked")
    assert r["ok"], r
    assert not (root / "_incoming" / "linked" / "leak").exists()


def test_role_manifest_and_register(root):
    from multi_agent.integrations import shell as S

    roles = {r["name"]: r["actions"] for r in SL.role_manifest()}
    assert roles == {"skills": ["fetch"]}

    class RT:
        def __init__(self):
            self.reg = {}

        def add_handler(self, cap, action, fn):
            self.reg[(cap, action)] = fn

    rt = RT()
    SL.register(rt)
    S.register(rt)
    assert set(rt.reg) == {("skills", "fetch"), ("shell", "run"), ("shell", "ssh")}