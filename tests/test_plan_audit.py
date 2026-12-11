"""规划草图裁决：缺标准拒派、判不了显式暴露、覆盖必留痕、改草图即失效。

这些用例全程零 token、零网络，直调动作执行体，和 audit/supervisor 的测法一致。
"""
import json

from multi_agent.integrations import plan_audit, plan_profiles, supervisor
from multi_agent.projects import Project


def _assert_cri(statement="产物字段齐全"):
    return {"kind": "assert", "statement": statement, "check": "fields_present"}


def _item(tid="T1", **kw):
    base = {"task_id": tid, "capability": "dev", "action": "implement",
            "acceptance": [_assert_cri()]}
    base.update(kw)
    return base


def _draft(*items):
    return {"version": "v1", "items": list(items)}


# ── 兜底：没接的技能也自动有「派单前必审」
def test_unknown_profile_falls_back_to_default():
    rec = plan_audit.gate(_draft(_item()), profile="no_such_skill")
    assert rec["profile"] == "default"
    assert rec["profile_fallback"] is True
    assert rec["frozen"] is True


def test_project_describe_exposes_plan_audit():
    class Bare(Project):
        name = "bare"
        roles = ()

    desc = Bare().describe()
    assert desc["plan_audit"] is None
    assert desc["plan_audit_profile"] == "default"


def test_profile_registry_has_all_skill_profiles():
    for name in ("default", "chain_scope", "balance_sheet", "debate", "pick", "spec"):
        assert name in plan_profiles.names()


# ── 缺标准：不能派单，且 Supervisor 覆盖也没用
def test_missing_acceptance_blocks_dispatch():
    rec = plan_audit.gate(_draft(_item(acceptance=[])))
    assert rec["frozen"] is False
    assert rec["delivery_status"] == "BLOCKED"
    assert rec["verdicts"][0]["verdict"] == "INFEASIBLE"
    assert rec["summary"]["criteria_coverage"] == 0.0

    overridden = plan_audit.gate(_draft(_item(acceptance=[])),
                                 overrides=[{"task_id": "T1", "by": "supervisor",
                                             "reason": "先做了再说"}])
    assert overridden["frozen"] is False
    codes = [f["code"] for f in overridden["verdicts"][0]["findings"]]
    assert "override_vetoed" in codes


def test_supervisor_refuses_unfrozen_draft():
    rec = plan_audit.gate(_draft(_item(acceptance=[])))
    out = supervisor.assign({"workstreams": [{"id": "T1", "acceptance": ["x"]}],
                             "plan_gate": rec})
    assert out["ok"] is False
    assert "拒派" in out["reason"]

    ok = plan_audit.gate(_draft(_item()))
    same = [{"id": "T1", "capability": "dev", "action": "implement",
             "acceptance": [_assert_cri()]}]
    disp = supervisor.assign({"workstreams": same, "plan_gate": ok})
    assert disp["ok"] is True
    assert disp["assignments"][0]["criteria"], "派工单必须带机器可判的判据"


# ── 判不了：显式暴露，不默认放行
def test_unstructured_acceptance_is_undetermined_not_pass():
    rec = plan_audit.gate(_draft(_item(acceptance=["接口要对齐"])))
    assert rec["frozen"] is False
    v = rec["verdicts"][0]
    assert v["verdict"] == "UNDETERMINED"
    assert v["confidence"] < 0.7
    assert rec["summary"]["undetermined"] == ["T1"]
    assert any(f["code"] == "acceptance_unjudgable" for f in v["findings"])


def test_score_criterion_needs_rubric_and_confidence():
    low = {"kind": "score", "statement": "报告质量", "rubric": "完整性", "threshold": 0.8,
           "confidence": 0.4}
    rec = plan_audit.gate(_draft(_item(acceptance=[low])))
    assert rec["verdicts"][0]["verdict"] == "UNDETERMINED"
    assert any(f["code"] == "low_confidence" for f in rec["verdicts"][0]["findings"])

    no_spec = plan_audit.gate(_draft(_item(acceptance=[{"kind": "assert", "statement": "x"}])))
    assert any(f["code"] == "criterion_spec_missing"
               for f in no_spec["verdicts"][0]["findings"])


# ── 覆盖：必须有 by/reason，异议原文留痕，交付降级
def test_override_keeps_dissent_and_degrades_delivery():
    draft = _draft(_item(acceptance=["接口要对齐"]))
    bad = plan_audit.gate(draft, overrides=[{"task_id": "T1", "by": "supervisor"}])
    assert bad["frozen"] is False, "覆盖没有理由视为无效"
    assert any(f["code"] == "override_invalid" for f in bad["verdicts"][0]["findings"])

    rec = plan_audit.gate(draft, overrides=[{"task_id": "T1", "by": "supervisor",
                                             "reason": "接口契约由下游任务 T2 先行冻结"}])
    assert rec["frozen"] is True
    assert rec["delivery_status"] == "PASS_WITH_RISK"
    assert rec["summary"]["overridden"] == ["T1"]
    assert rec["summary"]["unverified"] == ["T1"]
    entry = rec["dissent"][0]
    assert entry["statement"], "异议原文必须留痕"
    assert entry["override"]["by"] == "supervisor"
    item = rec["contract"]["items"][0]
    assert item["known_risk"] is True
    assert item["confidence_cap"] == rec["verdicts"][0]["confidence"], \
        "争议没解决，后续结论置信度不得高于审计原值"


# ── 一票否决：依赖环、接口对不上、不可逆动作
def test_dependency_cycle_is_not_overridable():
    rec = plan_audit.gate(_draft(_item("A", depends_on=["B"]),
                                 _item("B", depends_on=["A"])),
                          overrides=[{"task_id": "A", "by": "s", "reason": "r"},
                                     {"task_id": "B", "by": "s", "reason": "r"}])
    assert rec["frozen"] is False
    assert any(f["code"] == "dependency_cycle" for f in rec["verdicts"][0]["findings"])


def test_interface_mismatch_and_undeclared():
    up = _item("UP", outputs=["price"])
    down = _item("DOWN", inputs={"from": [{"task": "UP", "field": "volume"}]})
    rec = plan_audit.gate(_draft(up, down))
    assert any(f["code"] == "interface_mismatch" for f in rec["verdicts"][1]["findings"])

    down2 = _item("DOWN", inputs={"from": [{"task": "UP", "field": "price"}]})
    rec2 = plan_audit.gate(_draft(_item("UP"), down2))
    assert any(f["code"] == "interface_undeclared" for f in rec2["verdicts"][1]["findings"])
    assert rec2["verdicts"][1]["verdict"] == "UNDETERMINED"


def test_irreversible_action_needs_approval():
    rec = plan_audit.gate(_draft(_item(action="drop")))
    assert rec["frozen"] is False
    assert any(f["code"] == "irreversible_unapproved" for f in rec["verdicts"][0]["findings"])
    ok = plan_audit.gate(_draft(_item(action="drop", approval="user-20261210")))
    assert ok["frozen"] is True


# ── 改版：旧签字失效，但旧异议留痕
def test_draft_change_invalidates_frozen_contract():
    draft = _draft(_item())
    rec = plan_audit.gate(draft)
    assert plan_audit.verify_frozen(rec, draft)["ok"] is True

    changed = _draft(_item(acceptance=[_assert_cri("改了验收标准")]))
    verdict = plan_audit.verify_frozen(rec, changed)
    assert verdict["ok"] is False
    assert verdict["reason"] == "draft_changed"

    led = plan_audit.Ledger()
    rec2 = plan_audit.gate(changed, previous=rec, round_no=2, ledger=led)
    assert rec2["supersedes"]["fingerprint"] == rec["fingerprint"]
    assert led.of_kind("superseded"), "改版必须留痕"
    assert led.verify() is True


def test_ledger_detects_tampering():
    led = plan_audit.Ledger()
    plan_audit.gate(_draft(_item(acceptance=["x"])), ledger=led)
    assert led.verify() is True
    led.entries[0]["statement"] = "把反对意见改掉"
    assert led.verify() is False


def test_replan_round_limit_escalates():
    rec = plan_audit.gate(_draft(_item()), round_no=3)
    assert rec["frozen"] is False
    assert rec["escalated"] is True


# ── 技能继承：ChainScope 的任务卡零改动就能裁决
def test_chain_scope_cards_freeze_with_profile_default_criteria():
    draft = {"chain": "人形机器人链", "cards": [
        {"capability": "chain_upstream", "layer": "upstream", "title": "上游研究员",
         "fields": [{"key": "cr5", "desc": "供应商集中度"}]},
        {"capability": "chain_downstream", "layer": "downstream", "title": "下游研究员",
         "fields": [{"key": "orders", "desc": "订单是否落 PO"}]},
    ]}
    rec = plan_audit.gate(draft, profile="chain_scope")
    assert rec["frozen"] is True
    assert rec["summary"]["criteria_coverage"] == 1.0
    assert rec["verdicts"][0]["verdict"] == "FEASIBLE_WITH_CONDITION"
    assert all(c["source"] == "profile_default"
               for c in rec["contract"]["items"][0]["criteria"])
    assert rec["contract"]["items"][0]["conditions"], "url+query 条件要写进契约"

    no_fields = {"cards": [{"capability": "chain_upstream", "layer": "upstream"}]}
    bad = plan_audit.gate(no_fields, profile="chain_scope")
    assert bad["frozen"] is False
    assert any(f["code"] == "fields_contract_missing"
               for f in bad["verdicts"][0]["findings"])


# ── 规划报告：六节、分歧摘要、异议原文与覆盖理由都在
def test_report_section_contains_dissent_and_override():
    rec = plan_audit.gate(_draft(_item(acceptance=["接口要对齐"])),
                          overrides=[{"task_id": "T1", "by": "supervisor",
                                      "reason": "风险由 T2 承担"}], out_dir=None)
    md = plan_audit.section(rec)
    for title in ("## 规划与审计", "### 分歧摘要", "### 草图与冻结契约",
                  "### 逐项裁决", "### 反对意见留痕", "### 重规划与残余风险"):
        assert title in md
    assert "接口要对齐" in md
    assert "风险由 T2 承担" in md
    assert "PASS_WITH_RISK" in md
    assert md.index("### 分歧摘要") < md.index("### 逐项裁决"), "分歧摘要不要埋在后面"


def test_persist_writes_machine_and_human_readable(tmp_path):
    rec = plan_audit.gate(_draft(_item()), out_dir=tmp_path)
    assert (tmp_path / "plan_audit.json").exists()
    assert (tmp_path / "plan_audit.md").exists()
    assert (tmp_path / "plan_audit_ledger.json").exists()
    assert rec["summary"]["criteria_total"] == 1


def test_run_action_and_profiles():
    out = plan_audit.run_action("gate", {"draft": _draft(_item()), "profile": "default"})
    assert out["frozen"] is True
    assert "default" in plan_audit.run_action("profiles", {})["profiles"]
    rep = plan_audit.run_action("report", {"record": out})
    assert "规划与审计" in rep["markdown"]


# ── 台账落盘并发：后写者不能把先写者的条目覆盖掉
def test_ledger_save_merges_instead_of_overwriting(tmp_path):
    path = tmp_path / "led.json"
    a = plan_audit.Ledger()
    a.append("dissent", {"task_id": "A", "statement": "A 的异议"})
    a.save(path)

    # B 在 A 落盘之前就已建好（旧进程/旧读），只有自己的一条
    b = plan_audit.Ledger()
    b.append("dissent", {"task_id": "B", "statement": "B 的异议"})
    b.save(path)

    final = plan_audit.Ledger.load(path)
    assert final.verify() is True, "合并后哈希链必须自洽"
    tids = [e.get("task_id") for e in final.entries]
    assert tids == ["A", "B"], f"先写者被覆盖了：{tids}"


def test_ledger_save_rechains_fork_from_same_base(tmp_path):
    path = tmp_path / "led.json"
    base = plan_audit.Ledger()
    base.append("verdict", {"fingerprint": "f0"})
    base.save(path)

    a = plan_audit.Ledger.load(path)
    a.append("dissent", {"task_id": "A"})
    a.save(path)

    b = plan_audit.Ledger.load(path)  # 同一份旧底，各自追加
    b.entries = b.entries[:1]
    b.append("dissent", {"task_id": "B"})
    b.save(path)

    final = plan_audit.Ledger.load(path)
    assert final.verify() is True
    assert [e.get("task_id") for e in final.entries if e.get("task_id")] == ["A", "B"]


def test_verify_rejects_truncated_ledger(tmp_path):
    draft = _draft(_item())
    rec = plan_audit.gate(draft, out_dir=tmp_path)
    assert rec["frozen"] is True
    led_path = tmp_path / "plan_audit_ledger.json"
    assert led_path.exists()

    # 正常台账：verify 通过
    ok = plan_audit.run_action("verify", {"record": rec, "draft": draft,
                                          "ledger": str(led_path)})
    assert ok["ok"] is True

    # 台账被截断（异议被吞）：必须报 ledger_mismatch，而不是只看草图指纹
    led = plan_audit.Ledger.load(led_path)
    # 直接改盘模拟「整段被吞」：走 save() 会按合并语义把条目补回来
    led_path.write_text(json.dumps(led.entries[:-1], ensure_ascii=False),
                        encoding="utf-8")
    bad = plan_audit.run_action("verify", {"record": rec, "draft": draft,
                                           "ledger": str(led_path)})
    assert bad["ok"] is False and bad["reason"] == "ledger_mismatch"


# ── #126：plan_gate 必须由 plan_audit 签发，调用方自证不再受理
def test_forged_plan_gate_is_rejected():
    draft = _draft(_item())
    fp = plan_audit.fingerprint(plan_audit.normalize_draft(draft))
    forged = {
        "frozen": True, "fingerprint": fp,
        "contract": {"fingerprint": fp, "items": []},
        "delivery_status": "PASS", "round": 1, "profile": "default",
    }
    out = supervisor.assign({
        "workstreams": [{"id": "T1", "capability": "dev", "action": "implement",
                         "acceptance": [_assert_cri()]}],
        "plan_gate": forged}, {})
    assert out["ok"] is False and out["count"] == 0
    assert "签名无效" in out["reason"]
    assert plan_audit.verify_frozen(forged, draft)["reason"] == "gate_signature_invalid"


def test_signed_gate_rejects_post_audit_tampering():
    draft = _draft(_item())
    rec = plan_audit.gate(draft)
    assert plan_audit.verify_gate_signature(rec) is True

    # 改 frozen
    assert plan_audit.verify_gate_signature(dict(rec, frozen=False)) is False
    # 改契约内容（判据被掏空）但保留原指纹与签名
    tampered = json.loads(json.dumps(rec))
    tampered["contract"]["items"][0]["criteria"] = []
    assert plan_audit.verify_gate_signature(tampered) is False

    out = supervisor.assign({
        "workstreams": [{"id": "T1", "capability": "dev", "action": "implement",
                         "acceptance": [_assert_cri()]}],
        "plan_gate": tampered}, {})
    assert out["ok"] is False and "签名无效" in out["reason"]


def test_gate_key_from_env_binds_signature(monkeypatch):
    """跨进程部署用 MULTI_AGENT_PLAN_GATE_KEY 共享密钥；换密钥即拒。"""
    monkeypatch.setenv(plan_audit.GATE_KEY_ENV, "key-1")
    draft = _draft(_item())
    rec = plan_audit.gate(draft)
    assert plan_audit.verify_frozen(rec, draft)["ok"] is True

    monkeypatch.setenv(plan_audit.GATE_KEY_ENV, "key-2")
    verdict = plan_audit.verify_frozen(rec, draft)
    assert verdict["ok"] is False
    assert verdict["reason"] == "gate_signature_invalid"
