"""规划草图裁决的口径（PlanProfile）：把「这类任务怎么拆、拿什么验」从引擎里拆出来。

和 `audit_profiles.py` 同一条思路：**引擎通用，口径按项目声明**。

    · `audit_project` 管的是**末端**：报告写出来之后查口径/占位/日期；
    · `plan_audit`    管的是**派单前**：草图能不能做、每个子任务有没有可机器判定的验收标准。

新增一个技能只需要写一个 `PlanProfile` 子类并注册，**不改引擎、不改 Coordinator、
不改 Hub 协议**。不声明的项目一律落到 `default`——它只做零成本的通用检查
（DAG 闭合、验收标准能否落成判定器），所以**没接的技能也自动有「派单前必审」**。

子类可覆盖：
  · name / description
  · min_confidence        —— 判据置信度低于它就判 UNDETERMINED（不许默认放行）
  · allow_override        —— Supervisor 能不能覆盖审计结论强行派单
  · non_overridable_codes —— 这些发现**一票否决**，覆盖也不放行
  · irreversible_actions  —— 不可逆动作（删库/强推/对外发送），没有 approval 就拒派
  · default_criteria(item)—— 这类任务**天生该有**的验收标准（来源标 `profile_default`）
  · check_item(item)      —— 项目专属检查，返回 finding 列表
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

Finding = Dict[str, Any]


def finding(code: str, severity: str, message: str, *, where: str = "",
            evidence: Optional[Dict[str, Any]] = None, blocking: bool = False,
            overridable: bool = True) -> Finding:
    """一条草图发现。`blocking=True` 表示这一条足以拒派；`overridable=False` 表示一票否决。"""
    return {"code": code, "severity": severity, "message": message, "where": where,
            "evidence": evidence or {}, "blocking": bool(blocking),
            "overridable": bool(overridable)}


def criterion(kind: str, statement: str, **spec: Any) -> Dict[str, Any]:
    """声明一条验收判据。kind ∈ assert / compare / score，见 plan_audit.normalize_criterion。"""
    return {"kind": kind, "statement": statement, **spec}


class PlanProfile:
    """默认口径：只查「能不能派、能不能验」，不懂业务。"""

    name: str = "default"
    description: str = "通用兜底：DAG 闭合 + 每个子任务至少一条可机器判定的验收标准"
    min_confidence: float = 0.7
    allow_override: bool = True
    #: 一票否决：契约/依赖错了就是错了，覆盖只会把错误放大到每个执行者
    non_overridable_codes: frozenset = frozenset({
        "acceptance_missing", "dependency_missing", "dependency_cycle",
        "self_dependency", "interface_mismatch", "irreversible_unapproved",
    })
    irreversible_actions: frozenset = frozenset({
        "delete", "drop", "truncate", "push", "force_push", "send", "publish",
        "deploy", "migrate", "merge",
    })

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        """这类任务默认该带的验收标准；通用口径没有，缺标准就拒派。"""
        return []

    def conditions(self, item: Dict[str, Any]) -> List[str]:
        """「能做，但要先满足的条件」——满足才放行，且条件会写进冻结契约。"""
        return []

    def check_item(self, item: Dict[str, Any]) -> List[Finding]:
        return []


class ChainScopePlanProfile(PlanProfile):
    """产业链：四路研究员的任务卡。验收标准来自研究契约本身，不依赖模型自觉。"""

    name = "chain_scope"
    description = "产业链：字段契约 + 缺失必须写「未获取」+ 份额/CR5 必须带 url+query"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"fields_contract_missing"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        layer = item.get("layer") or ""
        return [
            criterion("assert", "只填本层契约字段，查不到的进 missing 并写「未获取」，不编造",
                      check="fields_contract", layer=layer),
            criterion("assert", "产出带 as_of / source / degraded；未配模型必须标 degraded",
                      check="provenance_fields", layer=layer),
        ]

    def conditions(self, item: Dict[str, Any]) -> List[str]:
        return ["份额 / CR5 / 市占类数字必须带 url + query，无链接不进报告（命中标「待核」）"]

    def check_item(self, item: Dict[str, Any]) -> List[Finding]:
        if not (item.get("fields") or []):
            return [finding("fields_contract_missing", "error",
                            "任务卡没有字段契约，研究员将各自发挥、接口对不上",
                            blocking=True, overridable=False)]
        return []


class BalanceSheetPlanProfile(PlanProfile):
    """平衡表：派单前就把勾稽与单位口径写死，末端 L1 规则同源自查。"""

    name = "balance_sheet"
    description = "供需平衡表：精炼总=原生+再生、供需差=总产-用量、单位量级"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"unit_unknown"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            criterion("assert", "refined_total = refined_primary + refined_secondary",
                      check="identity", expr="refined_total==refined_primary+refined_secondary"),
            criterion("assert", "surplus_deficit = refined_total - refined_usage",
                      check="identity", expr="surplus_deficit==refined_total-refined_usage"),
            criterion("assert", "单位在已知列表且数值落在量级区间", check="unit_magnitude"),
        ]

    def check_item(self, item: Dict[str, Any]) -> List[Finding]:
        from .audit_profiles import _UNIT_FACTORS  # 同源，不另抄一份单位表
        unit = (item.get("inputs") or {}).get("unit")
        if unit and str(unit).strip() not in _UNIT_FACTORS:
            return [finding("unit_unknown", "error", f"单位 `{unit}` 不在已知列表",
                            evidence={"unit": unit}, blocking=True, overridable=False)]
        return []






class PickPlanProfile(PlanProfile):
    """选股：名单可机械复核，不可交易标的入池一票否决。"""

    name = "pick"
    description = "选股：名单数、同类去重、可交易性"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"untradable"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            criterion("assert", "同类标的只保留一只，Top/Bottom 各自独立去重", check="dedup"),
            criterion("assert", "入池标的全部可交易（非停牌/非退市）", check="tradable"),
        ]


class SpecPlanProfile(PlanProfile):
    """开发工单：复用 interface-spec 的口径，破坏性迁移不许覆盖。"""

    name = "spec"
    description = "开发工单：接口七字段 + 验收项必须有文档依据"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"destructive_migration"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            criterion("assert", "接口七字段齐全且通过 spec_check", check="spec_check"),
            criterion("assert", "每条验收项都能在文档里找到依据（acceptance_uncovered=0）",
                      check="acceptance_covered"),
        ]

    def check_item(self, item: Dict[str, Any]) -> List[Finding]:
        if item.get("destructive") and not item.get("approval"):
            return [finding("destructive_migration", "error",
                            "破坏性迁移没有 approval，不允许覆盖放行",
                            blocking=True, overridable=False)]
        return []


class IndustryPlanProfile(PlanProfile):
    """行业盘面/轮动：排名必须覆盖全集、强弱互斥、涨跌幅自洽、当日数据。

    行业类任务最容易出的错不是「结论错」，而是「少采一半行业」「同一行业既强又弱」
    「拿昨天的数当今天」——这三样都能机器判，不必等报告写完再靠人看。
    """

    name = "industry"
    description = "行业盘面/轮动：全集完整、强弱名单互斥、涨跌幅自洽、数据为当日"
    non_overridable_codes = PlanProfile.non_overridable_codes | {"rank_incomplete"}

    def default_criteria(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 判据要按任务角色分派：取数步骤没有 top/bottom，拿排名判据去验它只会得到「判不了」。
        # 域边界（r14）：行情/资金流只能来自 datahub.stock，产能利用率/工业增加值只能来自 ak_data.edb。
        outputs = [str(x) for x in (item.get("outputs") or [])]
        action = str(item.get("action") or "")
        if "markdown" in outputs or action in ("build", "report"):
            return [criterion("assert", "报告带 source/as_of/degraded，引用可回查",
                              check="provenance_fields")]
        if {"top", "bottom"} & set(outputs) or action in ("rank", "select"):
            return [
                criterion("assert", "行业全集完整（门槛取契约 expected_count），名称与涨跌幅都不缺",
                          check="rank_complete"),
                criterion("assert", "强/弱名单互斥且各自不重复", check="rank_disjoint"),
                criterion("assert", "涨跌幅自洽：幅度合理、强弱单调、两单不交叉",
                          check="pct_sanity"),
                criterion("assert", "强弱标签与收益符号一致（普涨日不得写「下跌」）",
                          check="label_sign"),
                criterion("assert", "涨但资金净流出要披露（方向不一致，判低置信而非通过）",
                          check="flow_divergence"),
            ]
        return [
            criterion("assert", "行业全集完整（门槛取契约 expected_count）",
                      check="rank_complete"),
            criterion("assert", "字段来自其所属域：行情走 datahub.stock，产能/工业走 ak_data.edb",
                      check="domain_routing"),
            criterion("assert", "数据当日：as_of 贴 captured_at，且 event_date 不晚于抓取",
                      check="time_anchors"),
        ]

    def conditions(self, item: Dict[str, Any]) -> List[str]:
        return ["注明行业口径（新浪行业 / 申万一级 / 东财板块），不同口径的排名不可混用"]

    def check_item(self, item: Dict[str, Any]) -> List[Finding]:
        if not str(item.get("as_of") or ""):
            return []          # 由 freshness_window 判不了，这里不重复报
        return []


PROFILES: Dict[str, PlanProfile] = {}


def register(profile: PlanProfile, replace: bool = True) -> None:
    if not replace and profile.name in PROFILES:
        return
    PROFILES[profile.name] = profile


# 文本/新闻类口径（debate、policy_meeting）不在这里：它们在
# `multi_agent/frameworks/news/profiles.py`，加载该框架时注册。
for _p in (PlanProfile(), ChainScopePlanProfile(), BalanceSheetPlanProfile(),
           PickPlanProfile(), SpecPlanProfile(), IndustryPlanProfile()):
    register(_p)


def get(name: Optional[str]) -> PlanProfile:
    """按名字取口径；**未知名字一律落 default**，并如实标注，不静默当成已接入。"""
    if not name:
        return PROFILES["default"]
    return PROFILES.get(str(name), PROFILES["default"])


def resolved_name(name: Optional[str]) -> str:
    return get(name).name


def names() -> List[str]:
    return sorted(PROFILES)