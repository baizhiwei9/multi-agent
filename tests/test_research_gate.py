"""研究闸门测试：偷懒必须 fail，按轮次推进必须可判定。"""
from __future__ import annotations

from multi_agent.frameworks.research import ExplorationLoop, LazinessAuditor, RunRecord


def test_lazy_run_fails_with_named_codes():
    rec = RunRecord(
        target="industry_rotation_dynamic",
        source={"repo": "precious-task", "pulled": True, "commit": "", "ran_original": False},
        proxies=[{"used": "8 ETF", "official": "22 SW industries",
                  "official_available": True, "disclosed": False}],
        claims=[{"text": "2025 年化 10%", "numeric": True, "evidence": [], "verified": False}],
        attempts=[{"step": "run_original", "status": "skipped", "reason": ""}],
        rounds=[{"goal": "reproduce", "new_question": "", "evidence": []}],
        cost_model=False,
    )
    rep = LazinessAuditor(min_rounds=3).audit(rec)
    codes = {f["code"] for f in rep["findings"]}
    assert rep["verdict"] == "fail"
    assert {"no_source_pull", "not_original_code", "unverified_claim",
            "skip_without_reason", "proxy_undisclosed"} <= codes
    assert rep["score"] >= 50


def test_disciplined_run_passes():
    rec = RunRecord(
        target="industry_rotation_dynamic",
        source={"repo": "precious-task", "commit": "2078d3d", "pulled": True,
                "ran_original": True},
        proxies=[],
        claims=[{"text": "2025 收益 24.7%", "numeric": True,
                 "evidence": ["out/akdata_2025.csv"], "verified": True}],
        attempts=[{"step": "run_original", "status": "done", "reason": ""}],
        rounds=[
            {"goal": "reproduce", "new_question": "官方 30.83% 能否复现",
             "evidence": ["run_original.log"]},
            {"goal": "ablate", "new_question": "流形贡献多少",
             "evidence": ["ablation.csv"]},
            {"goal": "attack", "new_question": "随机因子能否达到",
             "evidence": ["placebo.json"]},
        ],
        cost_model=True,
        touched_target=True,
    )
    rep = LazinessAuditor(min_rounds=3).audit(rec)
    assert rep["verdict"] == "pass", rep
    assert rep["score"] < 20


def test_proxy_with_official_available_is_error():
    rec = RunRecord(
        target="t", source={"pulled": True, "commit": "x", "ran_original": True},
        proxies=[{"used": "akshare valuation", "official": "DataHub valuation",
                  "official_available": True, "disclosed": True, "justified": False}],
        claims=[], attempts=[], rounds=[], cost_model=True,
    )
    rep = LazinessAuditor(min_rounds=1).audit(rec)
    assert rep["verdict"] == "fail"
    assert any(f["code"] == "proxy_undisclosed" and f["severity"] == "error"
               for f in rep["findings"])


def test_exploration_escalates_and_rejects_stalled_round():
    loop = ExplorationLoop(max_rounds=7, min_evidence=1)
    assert loop.current()["key"] == "reproduce"
    stalled = loop.submit("", [])
    assert stalled["counted"] is False
    assert loop.current()["key"] == "reproduce"      # 没推进，目标不升级
    ok = loop.submit("官方 30.83% 能否复现", ["run.log"])
    assert ok["counted"] is True
    assert loop.current()["key"] == "ablate"
    assert loop.should_stop()["stop"] is False


def test_exploration_stops_after_two_stalled_or_max_rounds():
    loop = ExplorationLoop(max_rounds=3)
    loop.submit("", [])
    loop.submit("", [])
    assert loop.should_stop()["stop"] is True
    assert loop.should_stop()["reason"] == "two_stalled_rounds"

    loop2 = ExplorationLoop(max_rounds=2)
    loop2.submit("q1", ["e1"])
    loop2.submit("q2", ["e2"])
    assert loop2.should_stop()["reason"] == "max_rounds"


def test_custom_goal_can_be_appended():
    loop = ExplorationLoop(max_rounds=7)
    loop.add_goal("data_swap", "换数据源复核", ["两个源都跑"])
    assert loop.goals[-1]["key"] == "data_swap"
