"""发言的证据门槛：只表态不算发言，认缺算诚实，给方向必须有事实。"""
from __future__ import annotations

from examples.detective_panel import evidence as E


def test_bare_opinion_fails():
    d = E.check("立场：空。加息会影响债市，所以不能买。")
    assert d["ok"] is False and "可核对证据" in "".join(d["missing"])


def test_field_equals_value_passes():
    d = E.check("立场：空  证据：MA40=135.542 > MA160=135.426（2026-11-27），均线未下穿。")
    assert d["ok"] is True and len(d["facts"]) >= 1


def test_honest_gap_is_acceptable_but_not_a_conclusion():
    d = E.check("证据不足：维持对方结论，等周五收盘再看。")
    assert d["ok"] is True and d["honest"] is True and not d["facts"]


def test_direction_without_evidence_is_flagged_risky():
    d = E.check("看空，建议减仓。")
    assert d["ok"] is False and d["directional_without_evidence"] is True


def test_honest_gap_cannot_carry_direction():
    d = E.check("证据不足，但建议减仓。")
    assert d["directional_without_evidence"] is True and d["ok"] is False


def test_facts_extraction_shapes():
    facts = E.facts_in("spread_bp=38.78，分位 0.076，DR007=1.3799（2026-11-27），5 日 +1.6bp")
    joined = " ".join(facts)
    assert "38.78" in joined and ("1.6bp" in joined or "+1.6bp" in joined)


def test_attach_marks_gap_reason():
    out = E.attach({}, "立场：多  证据：收盘=135.670（2026-11-27）")
    assert out["evidence_ok"] is True and out["evidence_facts"]
    out2 = E.attach({}, "看空，减仓。")
    assert out2["evidence_ok"] is False and "方向却没有可核对证据" in out2.get("evidence_gap", "")


def test_retry_hint_names_the_format():
    hint = E.retry_hint(["可核对证据"])
    assert "字段>=<数值>" in hint or "字段" in hint
    assert "证据不足" in hint
