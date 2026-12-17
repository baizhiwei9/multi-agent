"""内置流水线：把"角色动作"编排成 DAG。

步骤字段
--------
- name / capability / action / params
- depends_on: 依赖的步骤名（默认空）
- when: 条件分支，如 {"step": "news", "path": "result.events", "op": "gt", "value": 0}
  （`path` / `value` 都支持 `${params.x}` 插值；容器与数字比较按 `len()`）
- timeout_s / max_retries
- run_on_skipped: 依赖被跳过时是否仍要跑（默认不跑）。`True` 表示任一依赖跳过都放行；
  列表（如 `["review"]`）表示所有被跳过的依赖都必须在列内
- emit: 把结果合并进共享通道，下游用 `${channels.x}` 取
  （`"news"` 或 `{"channel": "news", "path": "events", "merge": "append"}`；
  merge = replace / append / sum / merge）。多个并行分支写同一通道时用它合并，
  不用各自约定 key —— 对应 LangGraph 的 reducer。
- foreach: 动态扇出，`{"from": "${params.commodities}", "as": "item", "max": 20}`
  —— 列表每项注入同名变量，展开成 N 个并行任务，全部结束后按序收结果
  （对应 LangGraph 的 Send）。
- as_of: `True` 表示把 run 级截止日注入该步 `params["as_of"]`（步骤自己显式给了
  就不覆盖）。**只有声明的步骤才注入**：不认这个键的 handler 会变成非法关键字
  参数。流水线级另可写 `"as_of": "required"` —— 建 run 时缺截止日直接拒绝。
  目的见 `frameworks/asof.py`：回测/历史复盘不许看见未来。

参数模板
--------
`${params.x}` 取运行参数；`${steps.build.result.foo}` 取上游结果；
`${channels.news}` 取合并后的通道值；`${as_of}` 取 run 级截止日（未给则为空串）；
整个字符串就是一个模板时，返回原始类型（数字/对象），不是字符串。

断点续跑
--------
`coordinator.resume(run_id)` 用落库状态续跑：已成功/已跳过的步骤不重做，
只补未完成的（failed / running / pending）。对应 LangGraph 的 checkpointer。

审计（audit）接入
-----------------
每个流水线在「产出之后」都有一个 `audit` 步骤（capability=auditor），
级别由运行参数 `audit_level` 控制，**默认 `rule`（纯规则，0 网络 0 token）**：

| audit_level | 跑什么 | 成本 |
|---|---|---|
| `rule`（默认） | L1 规则：字段/单位/量级/一致性/新鲜度 | 0 token，纯本地 |
| `stat` | L1 + L2 统计：ADF/KPSS/断点/自相关/过拟合 | 0 token，需 numpy |
| `llm` | L1 + L2 + L3 语义审计 | **烧 token**，需 auditor 侧配 AUDIT_LLM_URL |

协调者（Coordinator）可以通过 `submit("coordinator","start", {... "audit_level":"llm"})`
直接把级别传下来；不传就是最省的 `rule`。
"""

from __future__ import annotations

BALANCE_SHEET = {
    "name": "balance_sheet",
    "description": "大宗收支平衡表：抓取 → 入库 → 新闻 → 修正判定 → 估算 → 报告 → **审计**",
    # 同波并行上限：build 之后 store_balance 与 news 可并行；news 之后
    # store_news 与 vet_news 可并行；report/audit/final 仍串行收口。
    "concurrency": 3,
    "steps": [
        # commodity 也要传：只传 category 时，跑 --params commodity=gold
        # A 端拿不到品种会退回默认 copper（与 futures_balance 同口径）
        {"name": "build", "capability": "A", "action": "build_sheet",
         "params": {"commodity": "${params.commodity}",
                    "category": "${params.category}"}, "timeout_s": 900},

        {"name": "store_balance", "capability": "db", "action": "write",
         "params": {"collection": "balance", "key": "${params.commodity}:latest",
                    "value": "${steps.build.result.results.${params.commodity}.balance}"},
         "depends_on": ["build"]},

        {"name": "news", "capability": "B", "action": "scan_news",
         "params": {"hours": "${params.hours}",
                    "commodity": "${params.commodity}",
                    "items": "${params.news_items}"}, "timeout_s": 300,
         "depends_on": ["build"]},

        {"name": "store_news", "capability": "db", "action": "append",
         "params": {"stream": "news", "payload": "${steps.news.result}"},
         "depends_on": ["news"]},

        {"name": "vet_news", "capability": "Q", "action": "verdict",
         "params": {"commodity": "${params.commodity}"},
         "depends_on": ["news"],
         "when": {"step": "news", "op": "gt", "value": 0,
                  "path": "result.by_commodity.${params.commodity}.major"}},

        {"name": "store_verdict", "capability": "db", "action": "write",
         "params": {"collection": "verdicts", "key": "${params.commodity}:latest",
                    "value": "${steps.vet_news.result}"},
         "depends_on": ["vet_news"]},

        {"name": "report", "capability": "E", "action": "report",
         "params": {"commodity": "${params.commodity}"},
         "depends_on": ["store_balance", "store_news"]},

        # ★ 审计：报告出完先审，再进终审 J。级别由 params.audit_level 控制
        {"name": "audit", "capability": "auditor", "action": "full",
         "params": {"balance": "${steps.build.result}",
                    "report": "${steps.report.result}",
                    "level": "${params.audit_level}"},
         "depends_on": ["report"], "timeout_s": 300},

        {"name": "final", "capability": "J", "action": "final_report",
         "params": {}, "depends_on": ["report", "audit"]},
    ],
}

STOCK_DAILY = {
    "name": "stock_daily",
    "description": "股票：宏观状态 + 微观辩证 → 入库 → 合并报告 → **审计**",
    # 同波并行上限：macro（宏观状态）与 micro（微观辩证）互不依赖，
    # 可并行取证据；micro 内部的 debate 多轮仍由该步骤自己串行。
    "concurrency": 2,
    "steps": [
        {"name": "macro", "capability": "macro", "action": "regime",
         "params": {"pmi": "${params.pmi}", "cpi_yoy": "${params.cpi_yoy}",
                    "policy_rate_delta": "${params.rate_delta}"}},

        {"name": "store_macro", "capability": "db", "action": "write",
         "params": {"collection": "stock_daily", "key": "${params.date}:macro",
                    "value": "${steps.macro.result}"},
         "depends_on": ["macro"]},

        {"name": "micro", "capability": "micro", "action": "dialectic",
         "params": {"revenue_growth": "${params.revenue_growth}",
                    "gross_margin_delta": "${params.margin_delta}",
                    "ocf_to_ni": "${params.ocf_to_ni}",
                    "accruals_ratio": "${params.accruals_ratio}"}},

        {"name": "store_micro", "capability": "db", "action": "write",
         "params": {"collection": "stock_daily", "key": "${params.date}:micro",
                    "value": "${steps.micro.result}"},
         "depends_on": ["micro"]},

        {"name": "merge", "capability": "report", "action": "merge",
         "params": {"date": "${params.date}"},
         "depends_on": ["store_macro", "store_micro"]},

        # ★ 审计：合并报告后审一遍（默认 rule，不联网）
        {"name": "audit", "capability": "auditor", "action": "report",
         "params": {"report": "${steps.merge.result}",
                    "level": "${params.audit_level}"},
         "depends_on": ["merge"], "timeout_s": 120},
    ],
}

DEMO = {
    "name": "demo",
    "description": "测试用最小流水线",
    "steps": [
        {"name": "produce", "capability": "demo", "action": "produce",
         "params": {"n": "${params.n}"}},
        {"name": "store", "capability": "db", "action": "write",
         "params": {"collection": "demo", "key": "${params.key}",
                    "value": "${steps.produce.result}"},
         "depends_on": ["produce"]},
        {"name": "consume", "capability": "demo", "action": "consume",
         "params": {"input": "${steps.store.result}"},
         "depends_on": ["store"]},
    ],
}

PIPELINES = {p["name"]: p for p in (BALANCE_SHEET, STOCK_DAILY, DEMO)}
