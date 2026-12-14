"""新闻/文本论证类的规划口径（从 core 的 plan_profiles 下沉而来）。

`debate`（多席辩论）与 `policy_meeting`（政策会议）都靠引用与通稿判据，
属文本论证类，不属通用框架。加载 `frameworks.news` 时注册进 core。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ...integrations.plan_profiles import PlanProfile, criterion, register

class DebatePlanProfile(PlanProfile):
    """多空辩论/对抗：分歧度与引用数可机器判，风控否决不许被覆盖。"""

    name = "debate"
    description = "多席评议：席位引用数、分歧度、风控闸门"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"risk_veto"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 新闻类任务的严格点不在字段勾稽，而在「来源 / 时效 / 事实与推断分离 / 来源等级」。
        # 分歧度是可复算的规则（不可调和项占比），因此给 0.75 置信度——低于
        # min_confidence(0.7) 的评分型判据会让这类任务永远判不了，等于没有验收。
        return [
            criterion("assert", "每席至少 2 条一手引用（数字须一手来源）",
                      check="min_citations", min=2),
            criterion("assert", "数字/份额类陈述必须带 url + query",
                      check="source_url_required"),
            criterion("assert", "新闻时效在窗口内（默认 2 天）",
                      check="freshness_window", window_days=2),
            criterion("assert", "事实与推断分开标注，事实段不得出现推断口吻",
                      check="fact_inference_split"),
            criterion("assert", "引用来源等级不低于权威媒体",
                      check="citation_tier", min_tier=2),
            criterion("assert", "事实行的转述层级 ≤2（通稿原文/官方媒体转述），机构解读只能进推断",
                      check="source_level", max_level=2),
            criterion("assert", "时效双锚：as_of 贴 captured_at，event_date 不晚于抓取",
                      check="time_anchors"),
            criterion("score", "多空分歧度达阈值，否则判「无分歧·不下结论」",
                      rubric="不可调和项占比 = 1 - 可调和项/总项",
                      threshold=0.2, confidence=0.75),
        ]

class PolicyMeetingPlanProfile(PlanProfile):
    """政策会议（政治局会议/经济工作会议/国常会）：多一条「必须引通稿原文」。

    会议类分析最怕两件事：把前天开的会说成昨天、把媒体解读当成通稿表述。
    前者由 event_date_consistency 抓，后者由 source_level + full_text_required 抓。
    """

    name = "policy_meeting"
    description = "政策会议：事件日期一致 + 通稿原文可回查 + 转述层级 + 事实/推断分离"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"full_text_unavailable"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            criterion("assert", "事件日期与事实行一致（不得把会期说错）",
                      check="event_date_consistency"),
            criterion("assert", "必须引通稿原文 url（gov.cn/news.cn），拿不到判不了",
                      check="full_text_required"),
            criterion("assert", "正文逐句核对：事实摘句必须能在通稿正文中定位（相似度 ≥0.85）",
                      check="full_text_verbatim", min_ratio=0.85),
            criterion("assert", "事实行转述层级 ≤2，机构解读只能进推断",
                      check="source_level", max_level=2),
            criterion("assert", "引用来源等级不低于权威媒体", check="citation_tier", min_tier=2),
            criterion("assert", "至少 2 条可回查引用", check="min_citations", min=2),
            criterion("assert", "时效双锚：as_of 贴 captured_at，event_date 不晚于抓取",
                      check="time_anchors"),
        ]

    def conditions(self, item: Dict[str, Any]) -> List[str]:
        return ["拿不到通稿原文时，结论必须标「仅二手转述」，不得表述为通稿原话"]

PROFILES = (DebatePlanProfile(), PolicyMeetingPlanProfile())


def register_all() -> None:
    """注册新闻类口径（幂等）。"""
    for profile in PROFILES:
        register(profile)
