# 项目开关：默认值、继承链、声明义务

当前只有**一个**开关：`wrap_up`（工具轮次快尽时收尾）。
`plan_graph`（允许跑模型画的图）**不在开关层**——它的执行入口从未接线，开了也不生效，已于
2026-12-17 从开关层整体移除（见 `spec/switches.json` 的 `reserved`）。留一个假开关比没有更糟。

## 一句话结论

**`wrap_up` 框架默认关；有流水线的项目必须显式声明**（写 `default_params["wrap_up"]`），
漏写由 `Project.validate()` 报问题。

## 三层继承

优先级从低到高：

| 层 | 写在哪 | 谁读 |
|---|---|---|
| 框架默认 | `base.py` 的 `WRAP_UP_DEFAULTS` | `normalize_wrap_up()` |
| 项目声明 | `Project.default_params["wrap_up"]` | `project.wrap_up_config()` |
| 调用方覆盖 | `coordinator.start(params)` | 该次运行的 params |

继承时子类只写差异：

```python
class DebateStockProject(StockMattProject):
    default_params = {
        **StockMattProject.default_params,      # 继承父类
        "wrap_up": {"enabled": True, "reserve_rounds": 1,
                    "by_role": {"judge": "给出 BULL/BEAR/NEUTRAL + 置信度 + 失效条件"}},
    }
```

`wrap_up: true` 是"开、其余取默认"的简写。

## 怎么确认开没开

1. `Project.describe()` 输出里带 `wrap_up` 的**生效值**；
2. `install_pipelines()` 把它随流水线登记进 spec，coordinator 只读 spec；
3. 每次 run 的快照带 `switches`。

## 什么时候才该开

**只在链路真会收到它时才开。** `wrap_up` 由框架的 LLM 步骤（`llm.chat`）消费；由 host agent
自己跑的链路（例如 debate_stock 的 8 席 prompt 包）收不到它，给它写声明等于空转。

## 不建议放的地方

- **skill / 提示词**：形成第二真相源。skill 只写用法。
- **只在 README 口头说明**：代码不读。

## 各项目现状（2026-12-17）：一律关

| 项目 | wrap_up | 说明 |
|---|---|---|
| framework: min-report / game-server / futures-balance / stock-matt / creative-workbench | 关 | 跑满工具轮次时再开 |
| ChainScope / MeetingAnaly / ResearchLab | 关 | 需要时开 |
| debate_stock / BalanceAI | 关 | host 自跑或结构化计算，收不到也不需要 |

## 未完成部分（别误读）

- `plan_graph` 已移除，不再有任何项目声明。要恢复：先接 `coordinator.run_graph`，用
  `max_depth` / `max_width` 做硬闸、复用死锁检测与 inflight 上限，再单独出规约与 PR。
- `wrap_up.by_role` 匹配顺序是 `step.role` → 步骤名 → `capability`；pipeline 里没写 `role`
  就用步骤名当键。