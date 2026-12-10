"""执行期验收：对照冻结契约判定，四态带证据；没实现的检查判不了，不假通过。"""
from multi_agent.integrations import plan_accept, plan_audit


def _contract(*items):
    return {"fingerprint": "fp-1", "items": list(items)}


def _item(tid="T1", criteria=(), **kw):
    base = {"task_id": tid, "criteria": list(criteria), "known_risk": False,
            "unverified": False, "confidence_cap": None, "fields": []}
    base.update(kw)
    return base


def _assert(check, **kw):
    return {"id": "c1", "kind": "assert", "statement": "s", "check": check,
            "confidence": 0.9, **kw}


# ── ChainScope 的两条口径判据
def test_fields_contract_passes_when_missing_is_disclosed():
    item = _item(criteria=[_assert("fields_contract")],
                 fields=[{"key": "cr5"}, {"key": "import_dependency"}])
    artifact = {"facts": {"n1": {"cr5": 0.6}},
                "missing": {"n1": ["import_dependency"]}}
    rec = plan_accept.accept(_contract(item), {"T1": artifact})
    assert rec["items"][0]["verdict"] == "PASS"
    assert rec["delivery_status"] == "PASS"
    assert rec["items"][0]["criteria"][0]["evidence"]["disclosed_missing"] == ["import_dependency"]


def test_fields_contract_fails_on_undisclosed_gap():
    item = _item(criteria=[_assert("fields_contract")], fields=[{"key": "cr5"}])
    rec = plan_accept.accept(_contract(item), {"T1": {"facts": {"n1": {}}, "missing": {}}})
    assert rec["items"][0]["verdict"] == "FAIL"
    assert rec["delivery_status"] == "FAIL"
    assert rec["items"][0]["criteria"][0]["evidence"]["undisclosed"] == ["cr5"]


def test_provenance_requires_degraded_when_simulated():
    crit = _assert("provenance_fields")
    ok = plan_accept.accept(_contract(_item(criteria=[crit])),
                            {"T1": {"source": "调用方证据", "degraded": True,
                                    "note": "未配模型端点", "as_of": "2026-12"}})
    assert ok["items"][0]["verdict"] == "PASS"

    bad = plan_accept.accept(_contract(_item(criteria=[crit])),
                             {"T1": {"source": "调用方证据", "degraded": False,
                                     "note": "未配模型端点"}})
    assert bad["items"][0]["verdict"] == "FAIL"
    assert any("degraded" in p for p in bad["items"][0]["criteria"][0]["evidence"]["problems"])


# ── 恒等式与比对
def test_identity_pass_fail_and_unjudgeable():
    crit = {"id": "i1", "kind": "assert", "check": "identity",
            "expr": "surplus==total-usage", "confidence": 0.9}
    ok = plan_accept.accept(_contract(_item(criteria=[crit])),
                            {"T1": {"total": 100, "usage": 90, "surplus": 10}})
    assert ok["items"][0]["verdict"] == "PASS"

    bad = plan_accept.accept(_contract(_item(criteria=[crit])),
                             {"T1": {"total": 100, "usage": 90, "surplus": 20}})
    assert bad["items"][0]["verdict"] == "FAIL"

    unknown = plan_accept.accept(_contract(_item(criteria=[crit])),
                                 {"T1": {"total": 100}})
    assert unknown["items"][0]["verdict"] == "UNJUDGEABLE"
    assert unknown["delivery_status"] == "PASS_WITH_RISK", "判不了不许算通过"


def test_compare_reports_diff_and_missing_field():
    crit = {"id": "b1", "kind": "compare", "baseline": {"price": 10, "unit": "吨"},
            "confidence": 0.85}
    ok = plan_accept.accept(_contract(_item(criteria=[crit])),
                            {"T1": {"price": 10, "unit": "吨"}})
    assert ok["items"][0]["verdict"] == "PASS"
    bad = plan_accept.accept(_contract(_item(criteria=[crit])),
                             {"T1": {"price": 12, "unit": "吨"}})
    assert bad["items"][0]["verdict"] == "FAIL"
    missing = plan_accept.accept(_contract(_item(criteria=[crit])), {"T1": {"price": 10}})
    assert missing["items"][0]["verdict"] == "UNJUDGEABLE"


# ── 评分型：不打分；没分就判不了，过了阈值但低置信要明说
def test_score_needs_external_score_and_confidence():
    crit = {"id": "s1", "kind": "score", "rubric": "完整性", "threshold": 0.8,
            "confidence": 0.6}
    no_score = plan_accept.accept(_contract(_item(criteria=[crit])), {"T1": {}})
    assert no_score["items"][0]["verdict"] == "UNJUDGEABLE"

    low = plan_accept.accept(_contract(_item(criteria=[crit])), {"T1": {}},
                             scores={"s1": 0.9})
    assert low["items"][0]["verdict"] == "LOW_CONFIDENCE"
    assert low["delivery_status"] == "PASS_WITH_RISK"

    below = plan_accept.accept(_contract(_item(criteria=[crit])), {"T1": {}},
                               scores={"s1": 0.5})
    assert below["items"][0]["verdict"] == "FAIL"

    confident = dict(crit, confidence=0.8)
    good = plan_accept.accept(_contract(_item(criteria=[confident])), {"T1": {}},
                              scores={"s1": 0.9})
    assert good["items"][0]["verdict"] == "PASS"


# ── 铁律：没实现的 check / 没产物，一律判不了
def test_unimplemented_check_is_unjudgeable_not_pass():
    rec = plan_accept.accept(_contract(_item(criteria=[_assert("spec_check")])),
                             {"T1": {"anything": 1}})
    assert rec["items"][0]["verdict"] == "UNJUDGEABLE"
    assert "没有实现" in rec["items"][0]["criteria"][0]["evidence"]["reason"]
    assert rec["delivery_status"] != "PASS"


def test_missing_artifact_and_missing_contract():
    rec = plan_accept.accept(_contract(_item(criteria=[_assert("dedup")])), {})
    assert rec["items"][0]["verdict"] == "UNJUDGEABLE"
    empty = plan_accept.accept({}, {})
    assert empty["ok"] is False
    assert empty["delivery_status"] == "UNJUDGEABLE"


def test_command_criterion_is_not_faked():
    rec = plan_accept.accept(_contract(_item(criteria=[
        {"id": "c9", "kind": "assert", "command": "pytest -q", "confidence": 0.9}])),
        {"T1": {}})
    assert rec["items"][0]["verdict"] == "UNJUDGEABLE"


# ── 覆盖派单：置信度封顶 + 交付降级
def test_known_risk_caps_confidence():
    item = _item(criteria=[_assert("provenance_fields")], known_risk=True, unverified=True,
                 confidence_cap=0.2)
    artifact = {"source": "调用方证据", "degraded": True, "as_of": "2026-12"}
    rec = plan_accept.accept(_contract(item), {"T1": artifact})
    got = rec["items"][0]
    assert got["verdict"] == "PASS"
    assert got["confidence"] == 0.2, "争议没解决，验收置信度不得高于审计原值"
    assert got["confidence_capped"] is True
    assert rec["delivery_status"] == "PASS_WITH_RISK"


def test_acceptance_section_lists_unjudgeable_and_evidence():
    item = _item(criteria=[_assert("spec_check"), _assert("provenance_fields")])
    rec = plan_accept.accept(_contract(item), {"T1": {"degraded": True, "source": "s"}})
    md = plan_accept.acceptance_section(rec)
    assert "### 执行期验收" in md
    assert "UNJUDGEABLE" in md
    assert "不算通过" in md
    assert "PASS_WITH_RISK" in md


def test_gate_and_accept_share_one_contract():
    """规划 → 草图裁决 → 冻结契约 → 执行期验收：同一份契约贯穿，不在验收时补标准。"""
    draft = {"cards": [{"capability": "chain_upstream", "layer": "upstream",
                        "fields": [{"key": "cr5"}]}]}
    rec = plan_audit.gate(draft, profile="chain_scope")
    assert rec["frozen"] is True
    out = plan_audit.run_action("accept", {
        "record": rec,
        "artifacts": {"chain_upstream_upstream": {
            "facts": {"n1": {"cr5": 0.5}}, "missing": {},
            "source": "调用方证据", "degraded": True, "as_of": "2026-12"}}})
    assert out["items"][0]["verdict"] == "PASS"
    assert out["fingerprint"] == rec["fingerprint"]
