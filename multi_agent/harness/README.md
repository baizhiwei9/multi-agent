# Harness：调用账本 + 预算 + 统一收尾

一次分析跑完，应用不需要自己写“调用图/费用/次数”的报表。这里固定产出：

```text
closeout.json            机器可读：summary/limits/roles/calls
closeout.md              人读：预算、按角色汇总、按调用顺序
role_call_graph.png      角色调用图：节点带 ×次数 / ¥费用；虚线=跳转，实线=调用
role_calls_cost.png      每角色调用次数与费用（有效/试错）
```

## 三个对象

- `CallEvent`：一次调用。`seq` 按调用发生顺序；`call_id` 重试不变、`attempt` 递增；
  换方法用 `transition=switch` + `switched_from`。
- `CallLedger`：只追加的事件流。角色汇总是视图，不是第二本账。
- `StudyController`：派单、重试、切换、预算判定与收尾。应用只填 `Policy` 和角色任务。

## 用法

```python
from multi_agent.harness import Policy, StudyController

ctl = StudyController("游戏产业链分析", "游戏产业链",
                      policy=Policy(max_calls=24, max_depth=6, max_width=8))
plan = ctl.dispatch("chain_orchestrator", "plan")
ctl.finish(plan.call_id, "ok", tokens=1200, cost=0.02)

up = ctl.dispatch("chain_upstream", "research", parent=plan.call_id)
ctl.finish(up.call_id, "failed", cost=0.05, reason="超时")
up2 = ctl.retry(up.call_id)                 # 同 call_id，attempt=2
ctl.finish(up2.call_id, "ok", tokens=2600, cost=0.08)

ctl.closeout("out/")
```

## 预算

`Policy(max_calls, max_depth, max_width, max_rounds, max_cost, currency)`。
超限抛 `BudgetExceeded`；收尾的 `limits` 里给“上限/已用/剩余/是否超”。

## 与现有模块的关系

- `observability/pipeline_map.py` 画的是**声明 DAG**；这里画的是**实际账本**（含重试、跳转、费用）。
- `integrations/logger.py` 记的是**遗憾台账**（gap/dev/opt，按问题指纹跨 run 累积）；
  这里记的是**调用台账**（按角色/调用）。两者用 `role + call_id` 关联，不合并。
- 应用侧只保留角色提示词、领域工具、验收/反证条件；编排与收尾不写在应用里。