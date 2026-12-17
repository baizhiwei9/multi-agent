# 项目开关：默认值、继承链、声明义务

两个开关：`wrap_up`（工具轮次快尽时收尾）与 `plan_graph`（允许跑模型画的图）。
规约在 `spec/switches.json`，本文只讲**怎么继承、怎么看开没开**。

## 一句话结论

**两个开关框架默认都是关。有流水线的项目必须显式声明**（写成 `default_params["wrap_up"]` /
`["plan_graph"]`），漏写由 `Project.validate()` 报问题——默认关是对的默认值，但"继承时
不知道这个项目开没开"是另一类错误，显式声明才能让每一层都看得见。

## 三层继承

优先级从低到高，后两层只是覆盖前一层：

| 层 | 写在哪 | 谁读 |
|---|---|---|
| 框架默认 | `base.py` 的 `WRAP_UP_DEFAULTS` / `PLAN_GRAPH_DEFAULTS` | `normalize_wrap_up()` / `normalize_plan_graph()` |
| 项目声明 | `Project.default_params["wrap_up"]` / `["plan_graph"]` | `project.wrap_up_config()` / `plan_graph_config()` |
| 调用方覆盖 | `coordinator.start(params)` | 该次运行的 params |

继承时子类只写差异，别抄全量：

```python
class DebateStockProject(StockMattProject):
    default_params = {
        **StockMattProject.default_params,      # 继承父类
        "wrap_up": {"enabled": True, "reserve_rounds": 1,
                    "by_role": {"judge": "给出 BULL/BEAR/NEUTRAL + 置信度 + 失效条件"}},
        "plan_graph": {"enabled": False},
    }
```

`wrap_up: true` 是"开、其余取默认"的简写；`plan_graph: true` 同理（但建议显式给
`max_depth` / `max_width`，动态图不限宽会把 inflight 打满）。

## 怎么确认开没开

三条路，都不靠读文档：

1. `Project.describe()` 输出里带 `wrap_up` / `plan_graph` 的**生效值**（也含 `default_params` 原文）；
2. `install_pipelines()` 把两者随流水线登记进 spec，coordinator 只读 spec，不必回查项目；
3. 每次 run 的快照带 `switches`，事后查"这次为什么没收口"看快照即可。

## 不建议放的地方

- **skill / 提示词**：模型会把值当指令执行，且与代码默认值形成第二真相源。skill 只写"本项目开了什么、意味着什么"。
- **只在 README 口头说明**：代码不读，改代码时不会同步。

## 各项目现状（2026-12-17）：默认一律关

| 项目 | wrap_up | plan_graph | 说明 |
|---|---|---|---|
| framework: min-report / game-server / futures-balance / stock-matt / creative-workbench | 关 | 关 | 需要时开 wrap_up（跑满轮次先收口） |
| ChainScope（产业链） | 关 | 关 | 需要时开（`chain_summary` 的定制收尾已写好） |
| MeetingAnaly | 关 | 关 | 需要时开 |
| ResearchLab | 关 | **开**（应用仓声明） | 唯一开 plan_graph 的项目；run_graph 已接线（#158） |
| debate-stock | 关 | 关 | 需要时开 wrap_up；多空顺序是语义要求，不建议开图 |
| BalanceAI | 关 | 关 | 结构化计算，两个都不需要 |

开关的默认值是**关**，项目里也显式写 false（validate 强制写出来）。要启用时只改该项目
`default_params` 里的 `enabled: false → true`；`reserve_rounds` / `by_role` 等口径已经写在
声明里，不用重新设计。

## 未完成部分（别误读）

- `plan_graph` 的执行入口已在 #158（`Coordinator.run_graph`）落地：验图 → 深度/宽度硬闸 →
  转 steps → 复用同一套 `_execute`（波次调度、死锁检测、inflight 上限都沿用）。本 PR 只负责
  恢复开关与声明，默认关；ResearchLab 在应用仓显式开（`enabled: True, max_depth: 6,
  max_width: 4`），其余项目保持关。
- `wrap_up` 的 `by_role` 匹配顺序是 `step.role` → 步骤名 → `capability`；项目若在
  pipeline 里没写 `role`，就用步骤名当键，写 `by_role` 时留意这一点。