import pytest

from multi_agent import skills


def _make(root, name, desc, body):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\ntags: a, b\n---\n{body}\n",
        encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    _make(tmp_path, "alpha", "第一技能：算利差", "## 口径\n用 10Y-2Y\n\n## 入口\nbond_strategies\n")
    _make(tmp_path, "beta", "第二个技能", "## 说明\n只有一句话\n" + "填充" * 900)
    return tmp_path


def test_index_has_no_body(root):
    out = skills.index(root)
    assert out["ok"] and out["count"] == 2
    names = [s["name"] for s in out["skills"]]
    assert names == ["alpha", "beta"]
    # 索引里不得出现正文内容
    flat = str(out)
    assert "10Y-2Y" not in flat and "填充" not in flat
    assert out["index_chars"] > 0


def test_load_full_and_sections(root):
    full = skills.load("alpha", root=root)
    assert full["ok"] and "10Y-2Y" in full["text"]
    assert full["sha256"] and full["bytes"] > 0
    assert skills.DISCLAIMER in full["text"]        # 注入免责声明必须在

    only = skills.load("alpha", root=root, sections=["入口"])
    assert "bond_strategies" in only["text"]
    assert "10Y-2Y" not in only["text"]
    assert only["sections"] == ["入口"]


def test_truncation_is_announced(root):
    out = skills.load("beta", root=root, max_chars=100)
    assert out["truncated"] is True
    assert "已截断" in out["text"] and "原长" in out["text"]


def test_bad_names_and_missing(root):
    for bad in ("../etc", "a/b", "", "x y"):
        out = skills.load(bad, root=root)
        assert out["ok"] is False and "不合法" in out["error"]

    miss = skills.load("gamma", root=root)
    assert miss["ok"] is False
    assert set(miss["available"]) == {"alpha", "beta"}


def test_missing_root_reports_clearly(tmp_path):
    out = skills.index(tmp_path / "nope")
    assert out["ok"] is False and "不存在" in out["error"]