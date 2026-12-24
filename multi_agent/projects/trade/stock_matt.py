"""股票 MATT 项目：stocks_matt_report 的 M1..M5 接到框架上。

与期货项目的差别（正好说明"审计口径按项目分"）
--------------------------------------------
- 角色是 M1 信息 / M2 宏观 / M3 微观 / M4 报告 / M5 校验 + 常驻新闻采集官；
- 审计走 `stock` profile（三表勾稽、应计质量、毛利率背离、EPS 一致），
  与 `balance_sheet` 的供需勾稽完全不同；
- 新闻是**正则规则**（零 token），不是期货那套供应链硬事件；
- 报告是 A 股日报模板，不是平衡表 7 段式。

继承方式一样：只改 roles / pipeline / audit_project / news / reporter。
注意 M5（校验）与审计官是两件事：M5 是流水线里的一个步骤（可打回），
审计官是流水线末尾的独立判定（pass/suspect/fail），两者可以同时存在。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from ..base import Project, RoleSpec
from ...frameworks.news.collectors import NewsCollector, RuleNewsCollector
from ..reporter import MattReporter, Reporter

Executor = Callable[[str, str, Dict[str, Any], Dict[str, Any]], Any]

MATT_PIPELINE: Dict[str, Any] = {
    "name": "stock_matt",
    "project": "stock-matt",
    "description": "A 股日报：信息 → 宏观 → 微观 → 报告 → 校验 → 审计",
    "steps": [
        {"name": "info", "capability": "M1", "action": "info_collect",
         "params": {"hours": "${params.hours}"}, "timeout_s": 600},

        {"name": "macro", "capability": "M2", "action": "macro_collect",
         "params": {"as_of": "${params.as_of}"}},

        {"name": "micro", "capability": "M3", "action": "micro_collect",
         "params": {"as_of": "${params.as_of}"}},

        {"name": "store_snapshot", "capability": "db", "action": "write",
         "params": {"collection": "stock_snapshot",
                    "key": "${params.as_of}:latest",
                    "value": {"info": "${steps.info.result}",
                              "macro": "${steps.macro.result}",
                              "micro": "${steps.micro.result}"}},
         "depends_on": ["info", "macro", "micro"]},

        {"name": "report", "capability": "M4", "action": "render_report",
         "params": {"as_of": "${params.as_of}"},
         "depends_on": ["store_snapshot"], "timeout_s": 300},

        {"name": "validate", "capability": "M5", "action": "validate",
         "params": {"strict": "${params.strict}"},
         "depends_on": ["report"]},

        {"name": "risk", "capability": "risk", "action": "brief",
         "params": {"data": "${params.market_data}", "asset_class": "equity"},
         "depends_on": ["validate"]},

        {"name": "risk_review", "capability": "auditor", "action": "review_brief",
         "params": {"brief": "${steps.risk.result}",
                    "modeler": "${params.proposal}",
                    "data": "${params.market_data}"},
         "depends_on": ["risk"]},

        # 第二个风控官：股票专用（全市场风控评分 → 总仓位上限 + 红灯否决）。
        # 与上面的通用 risk 并存：通用管指数/流动性/结构，这个只管“全市场风险偏好”这一层，
        # 且明确不适用期货/债券，所以只挂在股票项目里。
        # 风控评分由 stock_risk 自己取（零 token）：上层/技能已注入 risk_text /
        # risk_score 就直接用；没注入才调 data/market_risk 现算（DataHub 官方两个接口）。
        # 取不到时按 not_run 否决（仓位 0），但不让取数失败把整条流水线的审计级联跳过。
        {"name": "stock_risk", "capability": "stock_risk", "action": "brief",
         "params": {"data": {"asset_class": "equity",
                              "risk_text": "${params.risk_text}",
                              "risk_score": "${params.risk_score}"},
                    "as_of": "${params.as_of}",
                    "datahub_path": "${params.datahub_path}"},
         "depends_on": ["validate"]},

        {"name": "stock_risk_review", "capability": "auditor", "action": "review_brief",
         "params": {"brief": "${steps.stock_risk.result}",
                    "modeler": "${params.proposal}",
                    "data": "${params.market_data}"},
         "depends_on": ["stock_risk"]},

        {"name": "audit", "capability": "auditor", "action": "report",
         "params": {"project": "stock", "level": "${params.audit_level}"},
         "depends_on": ["validate", "risk_review", "stock_risk_review"]},

        {"name": "final", "capability": "J", "action": "final_report",
         "params": {"as_of": "${params.as_of}"},
         "depends_on": ["audit"]},
    ],
}


class StockMattProject(Project):
    name = "stock-matt"
    title = "A 股日报（MATT）"
    description = ("M1 信息 / M2 宏观 / M3 微观 / M4 报告 / M5 校验 + 新闻采集官；"
                   "口径由 stock profile 审计")
    audit_project = "stock"
    pipeline = MATT_PIPELINE
    requires_as_of = True
    default_params = {"as_of": "", "hours": 24, "strict": False, "audit_level": "rule",
                      # 股票专用风控官输入：风控评分技能的文字版与其结构化字段
                      "risk_text": "", "risk_score": {}, "datahub_path": "",
                      # 开关必须显式声明（spec/switches.json）：M1/M2/M3 跑满工具轮次时先收口
                      "wrap_up": {"enabled": False},
                      "plan_graph": {"enabled": False}}

    roles = [
        RoleSpec("M1", ["info_collect"], "消息面：抓取 → 正则过滤 → 事件抽取"),
        RoleSpec("M2", ["macro_collect"], "宏观：指数/利率/流动性/风格/全球"),
        RoleSpec("M3", ["micro_collect"], "微观：宽度/涨跌停/行业/个股异动/量价"),
        RoleSpec("M4", ["render_report"], "报告：模板填空 + 规则叙述（零 token）"),
        RoleSpec("M5", ["validate"], "校验：结构/数值/规则逻辑三层，可打回"),
        RoleSpec("news", ["watch"], "常驻新闻采集官：定时抓取，命中重大事件才通知"),
        RoleSpec("J", ["final_report"], "整轮终审：ok/degraded/blocked，纯离线"),
        RoleSpec("risk", ["brief"],
                "风控官（通用）：regime/指数信号/流动性/结构混沌/硬否决 → RISK_BRIEF"),
        RoleSpec("stock_risk", ["brief"],
                "风控官（股票专用）：全市场风控评分文字版 → 总仓位上限/红灯否决；期货债券不适用"),
        RoleSpec("adversary", ["argue", "decide"],
                 "多空辩论参与方：规则对手 argue（零 token）+ 裁决官 decide"
                 "（LLM 优先、规则兜底），不绑定具体 Agent"),
        RoleSpec("debate", ["run"],
                 "辩论编排：多空各说一轮算一轮，跑满后交裁决官；轮数/token 按 config/limits.json"),
        RoleSpec("supervisor", ["pack", "handoff", "ledger"],
                 "管理员/监理：送审件压缩与送审台账（多空辩论的结论留痕）"),
        RoleSpec("anomaly", ["scan", "verify"],
                 "反常席：立论前扫反常清单（反常识四类+高信息熵五类），四席认领或反驳，不判对错"),
        RoleSpec("equity_pick", ["pick"],
                 "行业多空 → 名单 → 仓位（组合层：只做多、权重按多空差归一化并封顶）"),
    ]

    def __init__(self, executor: Optional[Executor] = None,
                 fetch_news: Optional[Callable[[float], List[Dict[str, Any]]]] = None,
                 rules: Optional[Dict[str, List[str]]] = None,
                 reporter: Optional[Reporter] = None) -> None:
        self._executor = executor
        self._fetch_news = fetch_news
        self._rules = rules
        self._reporter = reporter or MattReporter()
        from ...integrations.adversary import PIPELINES
        from ...integrations.equity_pick import PIPELINE as PICK_PIPELINE
        self.extra_pipelines = (PIPELINES["equity_debate"], PICK_PIPELINE)

    def _handler(self, capability: str, action: str):
        def run(params: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
            if self._executor is None:
                return {"degraded": True, "ok": False,
                        "capability": capability, "action": action,
                        "reason": (f"{self.name} 未注入 executor："
                                   f"请在有 stocks_matt_report 的机器上执行 "
                                   f"{capability}/{action}，或注册 StockMattProject(executor=...)"),
                        "params": params or {}}
            return self._executor(capability, action, params or {}, ctx or {})
        return run

    #: 框架内置角色：由 integrations 注册，不落到 executor 桩上
    BUILTIN = {"adversary", "debate", "supervisor", "equity_pick", "stock_risk"}

    def handlers(self) -> Dict[str, Dict[str, Any]]:
        return {r.name: {a: self._handler(r.name, a) for a in r.actions}
                for r in self.role_specs() if r.name not in self.BUILTIN}

    def register(self, runtime: Any) -> None:
        super().register(runtime)
        client = getattr(runtime, "client", None)
        from ...integrations.adversary import register as register_adversary
        from ...integrations.debate import register as register_debate
        from ...integrations.supervisor import register as register_supervisor

        register_supervisor(runtime, client=client)
        register_debate(runtime, client=client)
        register_adversary(runtime)
        from ...integrations.data_feed import register as register_data
        from ...integrations.equity_pick import register as register_equity_pick
        from ...integrations.risk import register_stock as register_stock_risk
        register_data(runtime)
        register_equity_pick(runtime, client=client)
        # 股票专用风控官只在股票项目注册；期货/债券项目仍用通用 risk
        register_stock_risk(runtime)

    def news(self) -> Optional[NewsCollector]:
        return RuleNewsCollector(rules=self._rules, fetch=self._fetch_news)

    def reporter(self) -> Optional[Reporter]:
        return self._reporter