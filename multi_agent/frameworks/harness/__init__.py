"""Harness 自进化框架：profile 版本化 + 探针 A/B + 组合器裁决 + 人工确认的经验库。

三个部件
--------
- ``HarnessProfile``：外壳配置（步骤/prompt 片段/规则表引用/工具白名单/护栏预设/阈值）
  的可快照、可 diff 对象；``apply()`` 只产副本，H₀ 永不被改。
- ``run_probe`` + ``compose``：同一任务在两份 profile 下各跑一遍，只比行为；
  质量指标当闸门（不许降），效率指标当触发器（必须明显改善），两者都过才算更好。
- ``ExperiencePool``：只存「探针证明更好 **且** 用户点头」的条目；``retain`` 不提案、
  不存也不打扰人，丢弃只留一条轻量痕迹。

职责边界（别在这里加的东西）
----------------------------
- 不调模型：编辑器与「说人话」的摘要都由调用方传入，本框架只做判定与记账。
- 不改代码：profile 只覆盖可安全改的配置；Python 实现改动仍走 PR/CI。
- 不自动升级 H₀：经验攒够后是否合入基座，由人决定（见 docs/HARNESS_EVOLVE.md）。

设计约束：纯 stdlib、零 token。
"""
from __future__ import annotations

from .compose import (CANDIDATE_BETTER, DEFAULT_POLICY, EFFICIENCY_METRICS,
                      QUALITY_METRICS, RETAIN, Decision, compose)
from .evolve import (MODE_BATCH, MODE_INTERACTIVE, CandidateReport, Editor,
                     EvolveReport, run_evolve)
from .experience import (JUDGE_WORDS, ExperienceError, ExperiencePool, PendingEntry,
                         apply_experience, check_wording, render_question)
from .probe import (BehaviorTrace, ProbeResult, Runner, compare, run_probe)
from .profile import FIELDS, HarnessProfile, ProfileError

__all__ = [
    "HarnessProfile", "ProfileError", "FIELDS",
    "BehaviorTrace", "ProbeResult", "Runner", "run_probe", "compare",
    "Decision", "compose", "CANDIDATE_BETTER", "RETAIN",
    "DEFAULT_POLICY", "QUALITY_METRICS", "EFFICIENCY_METRICS",
    "ExperiencePool", "PendingEntry", "ExperienceError", "check_wording",
    "render_question", "apply_experience", "JUDGE_WORDS",
    "run_evolve", "EvolveReport", "CandidateReport", "Editor",
    "MODE_BATCH", "MODE_INTERACTIVE",
]