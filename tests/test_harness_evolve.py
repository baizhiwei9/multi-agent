"""Harness 自进化：profile / 探针 / 组合器 / 经验库 / 编排的机械约束。"""
import json

import pytest

from multi_agent.frameworks.harness import (
    CANDIDATE_BETTER, DEFAULT_POLICY, RETAIN, BehaviorTrace, ExperienceError,
    ExperiencePool, HarnessProfile, ProfileError, check_wording, compose,
    render_question, run_evolve, run_probe,
)


def _profile(pid="base", *, steps=None, prompts=None, limits=None, tools=None):
    return HarnessProfile(
        profile_id=pid,
        project="research",
        steps=list(steps or ["explore", "hypothesize", "verify", "report"]),
        prompts=dict(prompts or {"explore": "先盘点输入源"}),
        rules_ref="research-harness@2026-11",
        tools=list(tools or ["shell", "db"]),
        guard_preset="strict",
        limits=dict(limits or {"max_steps": 40}),
    )


def _trace(pid, *, steps=40, reflow=9, hyp=20, survived=13, claims=10, covered=8.8,
           reruns=3, tokens=1000):
    covered = int(covered)
    return BehaviorTrace(trace_id=f"{pid}-t", profile_id=pid, steps_executed=steps,
                         reruns=reruns, guard_reflows=reflow, hypotheses=hyp,
                         hypotheses_survived=survived, claims=claims,
                         claims_covered=covered, tokens=tokens)


# ---------------- profile ----------------

def test_fingerprint_is_content_addressed_and_id_independent():
    a = _profile("base")
    b = _profile("renamed")
    assert a.fingerprint() == b.fingerprint()

    c = _profile("base", steps=["explore", "verify", "report"])
    assert c.fingerprint() != a.fingerprint()


def test_apply_returns_copy_and_leaves_h0_untouched():
    base = _profile("base")
    before = base.to_dict()
    cand = base.apply({"limits": {"max_steps": 28}}, suffix="inv")

    assert cand is not base
    assert cand.limits == {"max_steps": 28.0}
    assert base.to_dict() == before, "H₀ 被改动了——这是硬错误"
    assert cand.profile_id == "base+inv"


def test_apply_rejects_unknown_field():
    base = _profile("base")
    with pytest.raises(ProfileError):
        base.apply({"code": "print(1)"})


def test_diff_lists_only_changed_fields_in_order():
    base = _profile("base")
    cand = base.apply({"limits": {"max_steps": 28}, "tools": ["shell"]})
    d = base.diff(cand)
    assert list(d) == ["tools", "limits"]
    assert d["tools"] == {"from": ["shell", "db"], "to": ["shell"]}
    assert cand.diff(base)["tools"]["from"] == ["shell"]
    assert base.diff(_profile("same")) == {}


def test_snapshot_roundtrip_and_tamper_detection(tmp_path):
    base = _profile("base")
    snap = base.snapshot(tmp_path, source="test")
    assert (snap / "profile.json").is_file()
    assert json.loads((snap / "manifest.json").read_text())["fingerprint"] == base.fingerprint()
    assert HarnessProfile.from_snapshot(snap).fingerprint() == base.fingerprint()

    # 同一指纹重复 snapshot 复用目录，不重复建
    assert base.snapshot(tmp_path) == snap

    # 手改内容但留着旧 manifest → 必须报错，不能当同一版
    payload = json.loads((snap / "profile.json").read_text())
    payload["limits"]["max_steps"] = 99
    (snap / "profile.json").write_text(json.dumps(payload))
    with pytest.raises(ProfileError):
        HarnessProfile.from_snapshot(snap)


def test_load_reports_missing_and_bad_json(tmp_path):
    with pytest.raises(ProfileError):
        HarnessProfile.load(tmp_path / "nope.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ProfileError):
        HarnessProfile.load(bad)


# ---------------- probe ----------------

def test_probe_metrics_and_undefined_ratios():
    base = _profile("base")
    cand = base.apply({"limits": {"max_steps": 28}}, suffix="inv")

    def runner(profile, task):
        if profile.profile_id == "base":
            return _trace("base", steps=40, reflow=9, hyp=20, survived=13)
        return _trace(profile.profile_id, steps=28, reflow=2, hyp=20, survived=14)

    probe = run_probe("task-1", base, cand, runner, task_key="task-1")
    assert probe.task_key == "task-1"
    assert probe.metrics["steps"] == {"baseline": 40.0, "candidate": 28.0, "delta": -12.0}
    assert probe.metrics["hypothesis_survival"]["candidate"] == pytest.approx(0.7)
    assert probe.change["limits"]["to"] == {"max_steps": 28.0}

    # 没提假设 → 比率无定义，不是 0
    empty = run_probe("t", base, cand, lambda p, _t: _trace(p.profile_id, hyp=0, survived=0, claims=0, covered=0))
    assert empty.metrics["hypothesis_survival"]["baseline"] is None
    assert empty.metrics["evidence_coverage"]["candidate"] is None


# ---------------- compose ----------------

def _probe_with(base_trace, cand_trace):
    base = _profile("base")
    cand = base.apply({"limits": {"max_steps": 28}}, suffix="inv")
    return run_probe("t", base, cand, lambda p, _t: base_trace if p.profile_id == "base" else cand_trace)


def test_quality_gate_blocks_faster_but_worse():
    probe = _probe_with(_trace("base", steps=40, reflow=9, hyp=20, survived=13, claims=10, covered=9),
                        _trace("base+inv", steps=20, reflow=1, hyp=20, survived=10, claims=10, covered=9))
    d = compose(probe)
    assert d.action == RETAIN
    assert any("quality_drop:hypothesis_survival" in r for r in d.reasons)


def test_efficiency_trigger_passes_when_quality_held():
    probe = _probe_with(_trace("base", steps=40, reflow=9, hyp=20, survived=13, claims=10, covered=8),
                        _trace("base+inv", steps=28, reflow=2, hyp=20, survived=13, claims=10, covered=8))
    d = compose(probe)
    assert d.action == CANDIDATE_BETTER
    assert any(r.startswith("efficiency_gain") for r in d.reasons)
    assert d.evidence == ["base-t", "base+inv-t"]


def test_no_gain_retains():
    probe = _probe_with(_trace("base"), _trace("base+inv"))
    d = compose(probe)
    assert d.action == RETAIN
    assert d.reasons == ["no_efficiency_gain"]


def test_insufficient_signal_retains_without_guessing():
    probe = _probe_with(_trace("base", hyp=0, survived=0, steps=40, reflow=9),
                        _trace("base+inv", hyp=0, survived=0, steps=20, reflow=1))
    d = compose(probe)
    assert d.action == RETAIN
    assert d.reasons[0].startswith("insufficient_signal")


def test_baseline_zero_ratio_retains():
    probe = _probe_with(_trace("base", hyp=10, survived=0, steps=40, reflow=9),
                        _trace("base+inv", hyp=10, survived=4, steps=20, reflow=1))
    d = compose(probe)
    assert d.action == RETAIN
    assert d.reasons[0].startswith("baseline_zero")


def test_policy_is_configurable():
    probe = _probe_with(_trace("base", steps=40, reflow=9),
                        _trace("base+inv", steps=37, reflow=8))
    assert compose(probe).action == RETAIN
    loose = dict(DEFAULT_POLICY, steps_improve=0.95)
    assert compose(probe, loose).action == CANDIDATE_BETTER


# ---------------- experience ----------------

def _better_pair():
    base = _profile("base")
    cand = base.apply({"limits": {"max_steps": 28}}, suffix="inv")
    probe = run_probe(None, base, cand, lambda p, _t:
                      _trace("base", steps=40, reflow=9) if p.profile_id == "base"
                      else _trace("base+inv", steps=28, reflow=2),
                      task_key="risk_study")
    return probe, compose(probe)


def test_propose_requires_candidate_better(tmp_path):
    pool = ExperiencePool(tmp_path)
    base = _profile("base")
    probe = run_probe(None, base, base.apply({"limits": {"max_steps": 40}}, suffix="x"),
                      lambda p, _t: _trace(p.profile_id), task_key="t")
    with pytest.raises(ExperienceError):
        pool.propose(probe, compose(probe))


def test_commit_requires_explicit_approval(tmp_path):
    pool = ExperiencePool(tmp_path)
    probe, decision = _better_pair()
    pending = pool.propose(probe, decision, summary="把对账约束前移")

    assert pool.commit(pending, approved=False) is None
    assert pool.entries() == []
    # 被拒也留痕，且不落摘要
    trace = json.loads((tmp_path / "discarded.jsonl").read_text().splitlines()[-1])
    assert trace["reason"] == "not_approved" and "summary" not in trace

    pending2 = pool.propose(probe, decision)
    entry = pool.commit(pending2, approved=True, boundary="仅适用于有对账约束的风控 study")
    assert entry["boundary"].startswith("仅适用于")
    assert len(pool.entries()) == 1


def test_pending_is_removed_after_commit(tmp_path):
    pool = ExperiencePool(tmp_path)
    probe, decision = _better_pair()
    pending = pool.propose(probe, decision)
    path = tmp_path / "pending" / f"{pending.entry_id}.json"
    assert path.is_file()
    pool.commit(pending, approved=True)
    assert not path.exists()


def test_wording_guard_rejects_model_judgement(tmp_path):
    pool = ExperiencePool(tmp_path)
    probe, decision = _better_pair()
    with pytest.raises(ExperienceError):
        pool.propose(probe, decision, summary="这个改动很有效，建议存")


def test_render_question_states_facts_without_verdict(tmp_path):
    pool = ExperiencePool(tmp_path)
    probe, decision = _better_pair()
    text = render_question(pool.propose(probe, decision, summary="把对账约束前移"))
    assert "是否存入经验库" in text
    assert "steps 40 → 28" in text
    assert "变动字段：limits" in text
    for word in ("建议", "值得", "很有效"):
        assert word not in text


def test_search_and_apply_experience(tmp_path):
    pool = ExperiencePool(tmp_path)
    probe, decision = _better_pair()
    pool.commit(pool.propose(probe, decision), approved=True, boundary="有对账约束时适用")

    assert len(pool.search(task_key="risk_study", keywords=["对账"])) == 1
    assert pool.search(task_key="other") == []

    base = _profile("base")
    from multi_agent.frameworks.harness import apply_experience
    replayed = apply_experience(base, pool.entries()[0])
    assert replayed.limits == {"max_steps": 28.0}
    assert base.limits == {"max_steps": 40.0}


# ---------------- evolve ----------------

def _runner(profile, task):
    gain = profile.limits.get("max_steps", 40) <= 28
    return _trace(profile.profile_id,
                  steps=28 if gain else 40, reflow=2 if gain else 9)


def test_batch_mode_never_writes_experience(tmp_path):
    pool = ExperiencePool(tmp_path)
    base = _profile("base")
    report = run_evolve(task_key="risk_study", baseline=base, task=None, runner=_runner,
                        editors={"invariant": lambda p, t: {"limits": {"max_steps": 28}}},
                        pool=pool, mode="batch")
    cand = report.candidates[0]
    assert cand.decision.action == CANDIDATE_BETTER
    assert cand.pending_id == "" and not cand.committed
    assert cand.note.startswith("candidate_better_not_saved")
    assert pool.entries() == []
    assert report.asked == 0


def test_interactive_asks_then_commits_only_on_yes(tmp_path):
    pool = ExperiencePool(tmp_path)
    base = _profile("base")
    questions = []

    report = run_evolve(
        task_key="risk_study", baseline=base, task=None, runner=_runner,
        editors={"invariant": lambda p, t: {"limits": {"max_steps": 28}}},
        pool=pool, mode="interactive",
        confirm=lambda q: (questions.append(q), {"approved": True, "boundary": "对账 study"})[1],
    )
    assert report.asked == 1 and report.committed == 1
    assert "是否存入经验库" in questions[0]
    assert pool.entries()[0]["boundary"] == "对账 study"


def test_interactive_no_answer_means_not_saved(tmp_path):
    pool = ExperiencePool(tmp_path)
    base = _profile("base")
    report = run_evolve(
        task_key="risk_study", baseline=base, task=None, runner=_runner,
        editors={"invariant": lambda p, t: {"limits": {"max_steps": 28}}},
        pool=pool, mode="interactive", confirm=lambda q: None,
    )
    assert report.asked == 1 and report.committed == 0
    assert pool.entries() == []
    assert (tmp_path / "discarded.jsonl").read_text().strip()


def test_interactive_requires_pool_and_confirm():
    base = _profile("base")
    with pytest.raises(ValueError):
        run_evolve(task_key="t", baseline=base, task=None, runner=_runner,
                   editors={}, mode="interactive")


def test_retain_never_asks(tmp_path):
    pool = ExperiencePool(tmp_path)
    base = _profile("base")
    asked = []
    report = run_evolve(
        task_key="risk_study", baseline=base, task=None,
        runner=lambda p, t: _trace(p.profile_id),
        editors={"invariant": lambda p, t: {"limits": {"max_steps": 40}}},
        pool=pool, mode="interactive",
        confirm=lambda q: asked.append(q) or True,
    )
    assert report.asked == 0 and not asked
    assert report.candidates[0].note == "retained"


def test_evolve_never_mutates_baseline_and_candidates_are_independent(tmp_path):
    base = _profile("base")
    before = base.to_dict()
    report = run_evolve(
        task_key="risk_study", baseline=base, task=None, runner=_runner,
        editors={"invariant": lambda p, t: {"limits": {"max_steps": 28}},
                 "domain": lambda p, t: {"prompts": {"verify": "先跑校验脚本"}}},
        mode="batch",
    )
    assert base.to_dict() == before
    kids = {c.profile_id for c in report.candidates if c.profile_id}
    assert kids == {"base+invariant", "base+domain"}
    assert report.baseline_fingerprint == base.fingerprint()


def test_empty_and_illegal_patches_are_recorded_not_fatal(tmp_path):
    base = _profile("base")
    report = run_evolve(
        task_key="t", baseline=base, task=None, runner=_runner,
        editors={"noop": lambda p, t: {},
                 "illegal": lambda p, t: {"code": "os.system('rm -rf /')"}},
        mode="batch",
    )
    notes = {c.editor: c.note for c in report.candidates}
    assert notes["noop"] == "empty_patch"
    assert notes["illegal"].startswith("patch_rejected")
    assert base.to_dict() == _profile("base").to_dict()


def test_require_efficiency_trigger_false_lets_quality_hold_pass():
    probe = _probe_with(_trace("base", steps=40, reflow=9),
                        _trace("base+inv", steps=37, reflow=8))
    assert compose(probe).action == RETAIN
    d = compose(probe, {"require_efficiency_trigger": False})
    assert d.action == CANDIDATE_BETTER
    assert "efficiency_trigger_disabled" in d.reasons


def test_reference_runner_failure_recorded_not_fatal(tmp_path):
    base = _profile("base")
    def broken(profile, task):
        raise RuntimeError("study 缺 candidates_csv")

    report = run_evolve(task_key="t", baseline=base, task=None, runner=broken,
                        editors={"invariant": lambda p, t: {"limits": {"max_steps": 28}}},
                        mode="batch")
    assert report.note.startswith("reference_runner_failed")
    assert report.reference_trace is None
    assert report.candidates == []


def test_candidate_runner_failure_recorded_not_fatal(tmp_path):
    base = _profile("base")
    def flaky(profile, task):
        if profile.profile_id == "base+broken":
            raise RuntimeError("候选 profile 导致流水线崩")
        return _trace(profile.profile_id, steps=40, reflow=9)

    report = run_evolve(
        task_key="t", baseline=base, task=None, runner=flaky,
        editors={"ok": lambda p, t: {"limits": {"max_steps": 40}},
                 "broken": lambda p, t: {"limits": {"max_steps": 20}}},
        mode="batch",
    )
    notes = {c.editor: c.note for c in report.candidates}
    assert notes["ok"] == "retained"
    assert notes["broken"].startswith("candidate_runner_failed")
    assert report.note == ""
    assert base.to_dict() == _profile("base").to_dict()