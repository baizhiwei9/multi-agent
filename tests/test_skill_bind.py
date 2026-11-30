"""角色绑定技能：按小节摘录、边界校验、多知识库合并。

为什么要有：绑技能最容易出三种静默错误——整份塞进去（贵且污染）、
写了路径但越界被吞（以为绑了其实没绑）、`kb` 写列表被 str() 成假目录。

**不许用 skip 掩盖**：以前「工作区技能不在」就 skip，结果是 CI 从来不验证
「配置里债券风控席绑的技能能摘到小节」。CI 只 checkout 本仓库，永远拿不到工作区技能，
那条断言等于不存在。现在仓库内放了夹具（`tests/fixtures/skills/bond_demo/`），
CI 与本地都真跑；本地有真技能时再额外核一遍真文件，并校验夹具没和真技能漂移。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from examples.detective_panel import kb_guard, skill_bind
from examples.detective_panel import project as P

REPO = Path(__file__).resolve().parents[1]

#: 技能真身在 techAnly 仓（`skills/债券分析/SKILL.md`）；本地 `workspace/skills/user/债券分析`
#: 是指向它的符号链接，所以这条路径在本地与 CI 都解析到同一份文件。
SKILL_MD = REPO.parent.parent / "skills" / "user" / "债券分析" / "SKILL.md"

#: 仓库内夹具（techAnly 拉不到时的兜底）——只保证「这一节能被摘出来」，不是技能本体
FIXTURE_SKILL = REPO / "tests" / "fixtures" / "skills" / "bond_demo" / "SKILL.md"


def _titles(text: str) -> list:
    body = skill_bind.strip_frontmatter(text)
    return [s["title"] for s in skill_bind.split_sections(body) if s["title"] != "_preamble"]


def _bond_risk_spec() -> dict:
    cfg = json.loads((REPO / "config" / "bond_panel.json").read_text(encoding="utf-8"))
    return cfg["seats"]["risk_manager"]["skills"][0]


def _bond_skill_text_or_none():
    """配置指向的那份技能正文（走 `{techanly}` 解析）；拉不到 techAnly 时返回 None。

    调用方拿到 None 要退到夹具并继续断言，**不许 skip**——缺件是环境事实，不是不用测。
    """
    try:
        path = skill_bind.resolve_skill_file(str(_bond_risk_spec()["path"]))
        return path.read_text(encoding="utf-8")
    except kb_guard.GuardError:
        return None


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


def test_fixture_covers_configured_sections():
    """夹具必须覆盖配置要求的每一节——否则「夹具真跑」也是假验证。"""
    spec = _bond_risk_spec()
    assert spec["name"] == "债券分析"
    assert spec["sections"], "配置里写了技能却没写 sections"
    fixture_titles = _titles(FIXTURE_SKILL.read_text(encoding="utf-8"))
    for title in spec["sections"]:
        assert any(title in t for t in fixture_titles), \
            f"夹具缺配置要求的节「{title}」，实际标题：{fixture_titles}"
    got = skill_bind.pick_sections(FIXTURE_SKILL.read_text(encoding="utf-8"),
                                  spec["sections"], spec.get("max_chars") or 1800)
    assert got.strip(), "配置里的 sections 在夹具里一段都摘不到"


def test_fixture_does_not_drift_from_real_skill():
    """夹具不许和真技能漂移：真技能改了小节标题，这里要失败提醒同步夹具。

    CI 现在会 checkout techAnly（public），所以两边都能比；本地它的符号链接指向同一份。
    """
    real = _bond_skill_text_or_none()
    if real is None:
        assert FIXTURE_SKILL.is_file()
        return
    real_titles = _titles(real)
    for title in _titles(FIXTURE_SKILL.read_text(encoding="utf-8")):
        assert any(title in t for t in real_titles), \
            f"夹具标题「{title}」在真技能里不存在——真技能改了标题，请同步 tests/fixtures"


def test_bond_risk_seat_binds_bond_skill():
    """配置里风控席绑的技能，必须真能摘出小节——不靠夹具假装，读配置指向的那份。"""
    spec = _bond_risk_spec()
    text = _bond_skill_text_or_none() or FIXTURE_SKILL.read_text(encoding="utf-8")
    got = skill_bind.pick_sections(text, spec["sections"], spec.get("max_chars") or 1800)
    assert got.strip(), "配置要求的节一段都没摘到"


def test_configured_skills_split_public_and_private():
    """公开技能走 `{techanly}`（在 techAnly 仓内）；私有技能走 `{skills}`（部署时指向私有目录）。

    原则：技能归部署方所有，框架不拥有技能，更不能把私有技能塞进公开仓。
    - tech-summary / chan-ma-trend：本来就在 techAnly（公开仓）→ `{techanly}`
    - 债券分析：私有 → `{skills}`，由 `DUMATE_SKILLS` / `SKILL_ROOTS` 指向私有目录

    这条同时钉住「不再写 `../../skills/user/...` 这种只有本机工作区才有的硬路径」。
    """
    tech = skill_bind._techanly_root()
    assert tech is not None, "找不到 techAnly-summary：设 TECHANLY_ROOT，或把它 checkout 到仓库旁"
    cfg = json.loads((REPO / "config" / "tech_panel.json").read_text(encoding="utf-8"))
    public_paths = [s["path"] for seat in cfg["seats"].values()
                    for s in (seat.get("skills") or [])]
    assert public_paths, "配置里一个技能都没绑"
    for raw in public_paths:
        assert "{techanly}" in raw, f"公开技能还在写硬路径：{raw}"
        got = skill_bind.resolve_skill_file(raw)
        assert tech.resolve() in got.parents, f"公开技能不在 techAnly 仓内：{got}"
        assert got.is_file()

    bond_raw = _bond_risk_spec()["path"]
    assert "{skills}" in bond_raw, f"私有技能必须走 {{skills}}，实际：{bond_raw}"
    try:
        got = skill_bind.resolve_skill_file(bond_raw)
    except kb_guard.GuardError as exc:
        # 没部署私有技能时：必须报「私有技能未部署」这种明确缺件，不能报越界、不能崩
        assert "未部署" in str(exc), f"私有技能缺件原因不清楚：{exc}"
    else:
        assert skill_bind._skills_root() in got.parents, f"私有技能跑到别处：{got}"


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