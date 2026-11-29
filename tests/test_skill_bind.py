"""角色绑定技能：按小节摘录、边界校验、多知识库合并。

为什么要有：绑技能最容易出三种静默错误——整份塞进去（贵且污染）、
写了路径但越界被吞（以为绑了其实没绑）、`kb` 写列表被 str() 成假目录。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from examples.detective_panel import kb_guard, skill_bind
from examples.detective_panel import project as P

SKILL_MD = (Path(__file__).resolve().parents[1].parent.parent
            / "skills" / "user" / "债券分析" / "SKILL.md")


def _need_skill():
    if not SKILL_MD.is_file():
        import pytest
        pytest.skip("工作区技能不在（CI 只 checkout 本仓库）")


def _tmp_skill(tmp_path, monkeypatch, name="债券分析"):
    """在测试里造一份等价技能，别依赖工作区里那份文件。"""
    path = tmp_path / "SKILL.md"
    path.write_text("## 预测与 Slope 入口\nslope.py 阈值 0.08/0.92，bond_strategies 入口\n\n"
                    "## 利差预测怎么做\n利差口径表\n", encoding="utf-8")
    monkeypatch.setenv("SKILL_ROOTS", str(tmp_path))
    return {"name": name, "path": str(path), "sections": ["预测与 Slope 入口"], "max_chars": 400}


def test_split_sections_and_pick():
    text = "# 标题\n前言\n\n## 甲节\n甲内容\n\n## 乙节\n乙内容\n"
    body = skill_bind.strip_frontmatter(text)
    titles = [s["title"] for s in skill_bind.split_sections(body)]
    assert titles == ["_preamble", "甲节", "乙节"]
    got = skill_bind.pick_sections(text, ["乙"], max_chars=100)
    assert "乙内容" in got and "甲内容" not in got


def test_pick_respects_max_chars():
    got = skill_bind.pick_sections("## 长\n" + "字" * 500, ["长"], max_chars=50)
    assert len(got) <= 50


def test_skill_block_carries_disclaimer(tmp_path, monkeypatch):
    specs = [_tmp_skill(tmp_path, monkeypatch)]
    block = skill_bind.skill_block(specs)
    assert block.startswith(skill_bind.DISCLAIMER[:8])
    assert "【技能：债券分析】" in block
    assert "预测与 Slope 入口" in block
    assert "bond_strategies" in block   # 真的摘到了正文，不是空壳


def test_skill_path_outside_roots_rejected(tmp_path):
    outside = Path("/tmp") / f"skill-{tmp_path.name}.md"
    outside.write_text("## 甲\n内容", encoding="utf-8")
    with pytest.raises(kb_guard.GuardError):
        skill_bind.resolve_skill_file(str(outside))
    outside.unlink(missing_ok=True)


def test_skill_block_reports_missing_file():
    block = skill_bind.skill_block([{"name": "不存在", "path": "no/such/SKILL.md",
                                     "sections": ["甲"]}])
    assert "未注入" in block and "不要假装读过它" in block


def test_bond_risk_seat_binds_bond_skill():
    cfg = json.loads(Path("config/bond_panel.json").read_text(encoding="utf-8"))
    specs = cfg["seats"]["risk_manager"]["skills"]
    assert specs and specs[0]["name"] == "债券分析"
    assert specs[0]["sections"]                      # 配了就要求真绑到节
    _need_skill()
    assert skill_bind.pick_sections(SKILL_MD.read_text(encoding="utf-8"),
                                   specs[0]["sections"], 1800)


def test_kb_accepts_multiple_dirs(tmp_path, monkeypatch):
    a, b = tmp_path / "kb_a", tmp_path / "kb_b"
    a.mkdir(); b.mkdir()
    (a / "a.md").write_text("国债 收益率 上行 规则A", encoding="utf-8")
    (b / "b.md").write_text("国债 收益率 下行 规则B", encoding="utf-8")
    monkeypatch.setenv("KB_ROOTS", str(tmp_path))
    text = P._kb_retrieve({"capability": "risk_manager", "focus": "国债收益率",
                           "kb": [str(a), str(b)]}, {"topic": "国债 收益率"})
    assert "规则A" in text and "规则B" in text      # 两个库都进来
    assert "kb_a/" in text and "kb_b/" in text      # 来源标到目录，分得清哪条来自哪


def test_person_skills_reach_prompt(tmp_path, monkeypatch):
    """绑定要真的进提示词：风控席拿到的 knowledge 块里必须有技能摘录。"""
    from examples.detective_panel import bond_agent as BA

    captured = {}

    def fake_ask(profile, system, prompt):
        captured["prompt"] = prompt
        return {"text": "风控结论：正常", "degraded": False, "usage": {}}

    def fake_kb(person, news, topic):
        captured["skills"] = person.get("skills")
        return skill_bind.skill_block(person.get("skills") or [])

    monkeypatch.setattr(BA, "_ask", fake_ask)
    monkeypatch.setattr(BA, "_kb", fake_kb)
    monkeypatch.setattr(BA.B, "risk_prompt", lambda state, gate, mgr: "【风控】")

    seat = {"kb": "", "skills": [_tmp_skill(tmp_path, monkeypatch)]}
    BA.risk_review({}, {"gate": "正常", "reasons": ["MA40 在 MA160 上方"]}, "经理：多",
                   {"seats": {"risk_manager": seat}})
    assert captured["skills"], "配置里的 skills 没传到席位"
    assert "债券分析" in captured["prompt"]
    assert "Slope" in captured["prompt"]


def _fake_skill(path, title, body_chars):
    path.write_text(f"## {title}\n" + "字" * body_chars, encoding="utf-8")
    return {"name": path.stem, "path": str(path), "sections": [title], "max_chars": 600}


def test_skills_do_not_share_budget(tmp_path, monkeypatch):
    """两个技能各自 600 字配额：前一个不许把后一个挤没。"""
    monkeypatch.setenv("SKILL_ROOTS", str(tmp_path))
    a = _fake_skill(tmp_path / "甲.md", "甲节", 500)
    b = _fake_skill(tmp_path / "乙.md", "乙节", 500)
    block = skill_bind.skill_block([a, b])
    assert "甲节" in block and "乙节" in block
    assert block.count("字") >= 400 * 2      # 两边正文都在，不是只剩一个


def test_bad_skill_does_not_block_good(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILL_ROOTS", str(tmp_path))
    good = _fake_skill(tmp_path / "好.md", "好节", 200)
    bad = {"name": "坏", "path": str(tmp_path / "不存在.md"), "sections": ["坏节"]}
    block = skill_bind.skill_block([bad, good])
    assert "【技能：坏】未注入" in block
    assert "【技能：好】" in block and "好节" in block


def test_two_roles_do_not_see_each_other_skills(tmp_path, monkeypatch):
    """角色绑定：绑在角色上，同一 Agent 换角色不串。"""
    monkeypatch.setenv("SKILL_ROOTS", str(tmp_path))
    monkeypatch.setenv("KB_ROOTS", str(tmp_path))
    role_a = _fake_skill(tmp_path / "甲技能.md", "甲节", 60)
    role_b = _fake_skill(tmp_path / "乙技能.md", "乙节", 60)
    txt_a = P._kb_retrieve({"capability": "role_a", "skills": [role_a]}, {"topic": "x"})
    txt_b = P._kb_retrieve({"capability": "role_b", "skills": [role_b]}, {"topic": "x"})
    assert "甲节" in txt_a and "乙节" not in txt_a
    assert "乙节" in txt_b and "甲节" not in txt_b
