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

## 各项目现状（2026-12-17）

| 项目 | wrap_up | plan_graph | 理由 |
|---|---|---|---|
| framework: min-report / game-server / futures-balance / stock-matt | 开 | 关 | 多步跑满轮次时先收口 |
| ChainScope（产业链） | 开（`chain_summary` 定制） | 关 | 四路研究 + 汇总，汇总席最容易跑满 |
| MeetingAnaly | 开 | 关 | 五源发现 + 正文核验 |
| ResearchLab | 开（`research_eval` 定制，reserve 2） | **开**（depth 6 / width 4） | 探索型，研究天然按数据决定下一步 |
| debate-stock | 开（bull/bear/judge 定制） | 关 | 多空顺序是语义要求，不允许改图 |
| BalanceAI | 关 | 关 | 结构化计算，不跑长工具链 |

## 未完成部分（别误读）

- `plan_graph` 目前只到**开关与声明**：`coordinator` 的执行入口（`run_graph`）还没接线，
  所以即使 ResearchLab 开了，动态图也不会真的跑。接线时要用 `max_depth` / `max_width`
  做硬闸，并复用现有的死锁检测与 inflight 上限。
- `wrap_up` 的 `by_role` 匹配顺序是 `step.role` → 步骤名 → `capability`；项目若在
  pipeline 里没写 `role`，就用步骤名当键，写 `by_role` 时留意这一点。