"""演示：同一条"研究"，偷懒版 vs 纪律版，闸门怎么判。"""
from __future__ import annotations

import json

from .laziness import LazinessAuditor, RunRecord


def lazy_actual() -> RunRecord:
    """复盘这次的真实偷懒路径（22F/8ETF/没拉仓库/没跑原实现）。"""
    return RunRecord(
        target="",
        source={"repo": "pt-src 快照", "pulled": False, "ran_original": False},
        proxies=[
            {"used": "22 因子快照", "official": "precious-task 原仓库",
             "official_available": True, "disclosed": False},
            {"used": "8 ETF 代理", "official": "22 申万一级行业",
             "official_available": True, "disclosed": False},
        ],
        claims=[
            {"text": "策略 2025 年化 10%+", "numeric": True,
             "evidence": [], "verified": False},
            {"text": "40% 是 2025 单年", "numeric": True, "evidence": [], "verified": False},
        ],
        attempts=[
            {"step": "clone precious-task", "status": "skipped", "reason": ""},
            {"step": "run run_daily_22f.py", "status": "skipped", "reason": ""},
        ],
        rounds=[{"goal": "reproduce", "new_question": "", "evidence": []}],
        cost_model=False,
        touched_target=False,
    )


def disciplined() -> RunRecord:
    return RunRecord(
        target="industry_rotation_dynamic",
        source={"repo": "precious-task", "commit": "2078d3d", "pulled": True,
                "ran_original": True},
        proxies=[{"used": "akshare 申万估值", "official": "DataHub 估值",
                  "official_available": False, "disclosed": True, "justified": True}],
        claims=[
            {"text": "2025 收益 24.7%", "numeric": True,
             "evidence": ["out/akdata_2025.csv", "cmd.txt"], "verified": True},
            {"text": "全区间累计 44.0%", "numeric": True,
             "evidence": ["out/akdata_full.csv"], "verified": True},
        ],
        attempts=[{"step": "run original engine", "status": "done", "reason": ""}],
        rounds=[
            {"goal": "reproduce", "new_question": "官方 30.83% 能否复现",
             "evidence": ["run_original.log"]},
            {"goal": "ablate", "new_question": "流形/闸门/防御各贡献多少",
             "evidence": ["ablation.csv"]},
            {"goal": "attack", "new_question": "随机因子分布能否达到",
             "evidence": ["placebo.json"]},
        ],
        cost_model=True, touched_target=True,
    )


def main() -> int:
    a = LazinessAuditor(min_rounds=3)
    for name, rec in (("lazy_actual", lazy_actual()), ("disciplined", disciplined())):
        rep = a.audit(rec)
        print(f"\n=== {name} → {rep['verdict']} (score={rep['score']}) ===")
        for f in rep["findings"]:
            print(f"  [{f['severity']}] {f['code']}: {f['message']}")
    objective_demo()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def objective_demo() -> None:
    import json
    from .objective import check_plan, demo_contract
    c = demo_contract()
    tda = {"target": "pt-src/case/tda_spd", "deliverable": "TDA-SP策略优化报告",
           "steps": [{"kind": "execute"}, {"kind": "execute"}]}
    good = {"target": "multi_agent.frameworks.research",
            "deliverable": "探索闸门机制（代码+测试）",
            "steps": [{"kind": "hypothesis"}, {"kind": "test"}, {"kind": "kill"}]}
    for name, plan in (("当时的计划（TDA）", tda), ("修正后的计划", good)):
        rep = check_plan(c, plan)
        print(f"\n=== {name} → {'PASS' if rep['ok'] else 'REJECT'} ===")
        for f in rep["findings"]:
            print(f"  [{f['severity']}] {f['code']}: {f['message']}")
