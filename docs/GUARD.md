# 防偷懒闸门（guard）：钩子 + 验证器

> 解决一个问题：**模型"少做一点再估一下"，框架能不能当场判出来。**
> 答案是能——把验收从"模型自述"换成"代码数数"，判不过就不许过。

实现：`multi_agent/guard.py`（验证器 + 钩子 + 收集器）、
`multi_agent/coordinator.py`（`_guard_check` / `_guard_fail` 接入点）。

---

## 1. 为什么提示词劝不住

这类行为不是幻觉，是模型主动选的"趋简策略"：多步任务省略步骤、抽样代替全量、
用"约/大概/按比例推算"收尾。你越强调"必须 1000 条"，它越是在同一个策略空间里
权衡"省点 token 也能过"。唯一有效的做法是让"没做完"在系统层面交不了差：

| 模型的手法 | 框架的应对 |
| --- | --- |
| 只做 300 条，总结里说"已完成 1000" | 验证器不读总结，只数结构化结果 |
| 同一条重复 1000 次充数 | `unique_by` 去重后条数不够 → `forged` |
| 编几条假数据补位 | 每条要 `tool_call_id` / `response_hash`，缺了 → `forged` |
| 把 10 改成 6 再说"100% 完成" | 分母来自调用方，`goal` 只读，模型改不了 |
| 用"按比例推算"应付 | `forbid_estimate` 命中估算词 → `drift` |

---

## 2. 默认就开：不用写任何东西

**默认对所有步骤生效**，不需要声明。这是这一版最关键的行为：不配也有闸门。

默认（`auto`）只判一件事，但这一件正好是"少做"的核心：

> 结果里有列表 + 参数里有目标条数 → 按条数判，不够就是 `incomplete`，直接失败。

参数里的 `target_count` / `target` / `expected_count` / `expected` / `want` /
`want_count` / `count` / `total` / `n`，任意一个能转成正整数就当分母。所以这样
就够了，一个 `guard` 字都不用写：

```python
{"name": "collect", "capability": "S", "action": "fetch_holders",
 "params": {"target": 1000}}
```

**判不了的时候不判**：写入类步骤返回 `null`、空新闻日返回 `{"events": []}`、
参数里根本没有目标条数——一律放行。武断判失败会把正常流水线打挂，这一点实测过
（第一版默认"结果非空"，25 个用例当场挂掉，其中 `store` 这类写入步骤的合法结果
就是 `null`）。

**要更严就声明**（可选，不是必须）：

```python
{"name": "collect", "capability": "S", "action": "fetch_holders",
 "params": {"target": "${params.holder_target}"},
 "guard": {"path": "records",          # 结果里哪个字段是列表（默认自动找 records/items/...）
           "min": "${params.holder_target}",   # 条数下限，可引用运行参数
           "unique_by": "id",          # 去重键：去重后仍要 >= min
           "required": ["id", "amount"],       # 必填字段
           "sources": ["tool_call_id"],        # 来源凭证，缺了判 forged
           "forbid_estimate": True,             # 结果里出现"估算"类词判 drift
           "on_fail": "reflow",                 # fail / reflow / retry
           "max_retries": 1}}
```

简写：`"guard": "nonempty"` / `"complete"` / `"strict"`，见 `guard.PRESETS`。

| 字段 | 作用 | 判成什么 |
| --- | --- | --- |
| `path` | 列表在结果的哪个路径 | 取不到 → `missing` |
| `min` / `target` | 条数下限 | 不足 → `incomplete` |
| `unique_by` | 去重键 | 有重复 → `forged`；去重后不足 → `incomplete` |
| `required` | 每条必填字段 | 缺字段 → `incomplete` |
| `sources` | 每条必须带的凭证 | 缺凭证 → `forged` |
| `forbid` | 结果文本里禁止出现的内容 | 命中 → `drift` |
| `forbid_estimate` | 禁止估算词 | 命中 → `drift` |
| `expected_calls` | 期望的调用次数（结果里 `calls` 字段） | 不足 → `incomplete`；没附 → `forged` |
| `checks` | 显式检查列表，覆盖上面的简写 | 逐条跑 |
| `on_fail` | 判不过怎么处置 | 见下节 |
| `max_retries` | `on_fail=retry` 的重试预算 | 用完转 fail |

**配错在 `start()` 时就抛**（`on_fail` 非法、`min` 不是数字、`guard` 不是对象），
不会等到执行期才发现闸门是坏的。

---

## 3. 三种处置

| `on_fail` | 动作 | 用在哪 |
| --- | --- | --- |
| `fail`（缺省） | 步骤置 `failed`，`error.code=guard_failed`，下游 `upstream_failed` | 一次性动作，重做没意义 |
| `retry` | 本步骤重新排队，最多 `max_retries` 次，**不重跑上游** | 抖动型失败（接口偶尔超时） |
| `reflow` | 打回 `reflow.to` 指定的上游，轮次沿用 `reflow.max_rounds`；耗尽标 `reflow_exhausted` | 上游给的条件本身不足（如"目标条数"传少了） |

未写 `on_fail` 时：有 `reflow` 声明就走 `reflow`，否则 `fail`。

重试用的是新幂等键（`...:g{n}`），否则会命中上一轮的旧回执、拿回同一份不足量结果——
这和 `reflow` 的 `...:k{n}` 是同一个坑。

---

## 4. Agent 内部收集（模型自己调工具时）

模型在 handler 里自己调工具、自己攒结果，用 `Collector`：

```python
from multi_agent.guard import Collector, Goal, GuardFailed, sha256_of

goal = Goal(target_count=1000, dedup_key="id",
            required_fields=("id", "amount"),
            source_fields=("tool_call_id", "response_hash"))

col = Collector(goal)
for row, resp in fetch_pages(...):
    col.add(row, tool_call_id=resp.call_id, response_hash=sha256_of(resp.body))

col.assert_complete()    # 不够就抛 GuardFailed，任务失败——不返回"估算值"
```

- `add` 同一个 `dedup_key` 是**覆盖**不是追加：重试不会把 300 条变成 600 条。
- `col.missing()` 给还差多少，可直接作为下一轮补采的输入。
- `col.note_call(name, returned=n)` 记录真实调用次数，供过程层核对。
- 不想抛异常就用 `col.verdict()`，自己决定怎么处置。

`Goal` 是冻结的：`target_count` 由调用方给定，模型拿到的只是副本。

---

## 5. 自定义验证器（钩子）

```python
from multi_agent.guard import HOOKS

@HOOKS.on("on_result")
def no_placeholder(result, spec, ctx):
    if "TODO" in str(result):
        return {"ok": False, "verdict": "incomplete", "message": "结果里还有 TODO"}
    return None            # 返回 None 表示这条钩子不表决
```

| 点位 | 时机 | 参数 |
| --- | --- | --- |
| `before_step` | 派发前 | `step, params, ctx` |
| `after_step` | 结果落库前 | `step, result, verdict` |
| `on_result` | 结果级判定 | `result, spec, ctx` |
| `on_verdict` | 判定出结论后 | `verdict, step, ctx` |

钩子抛异常不会拖垮流水线：异常被记成一条 `missing` 判定，仍然拦得住。

---

## 6. 和既有机制的分工

| 机制 | 管什么 | 判什么 |
| --- | --- | --- |
| `plan_graph` | 计划能不能执行 | 结构 / 可判定 / 可证伪 / 可复现 |
| `adjudicate` | 结论站不站得住 | 每条原因可证伪 + 可复现，缺数据 `UNJUDGEABLE` |
| **`guard`** | 活干完没有 | 条数 / 去重 / 字段 / 凭证 / 估算词 |
| `reflow` | 判不过怎么打回 | 打回目标 + 轮次封顶 |

四者不重叠：`plan_graph` 验图，`adjudicate` 验理，`guard` 验数，`reflow` 管回流。

---

## 7. 观测

- 步骤上有 `guard` 字段：`{"ok", "verdict", "message", "findings", "detail"}`。
- 判不过时步骤 `error.code = guard_failed`，`error.findings` 带前 20 条问题。
- 整个 run 有 `guard: {"failed": [{step, verdict, message}], "count": N}`。
- `status` / `wait` 直接能读，不用翻日志。

---

## 8. 默认开启与怎么关

默认 `auto`，不设任何环境变量就是它。三层优先级从高到低：

| 关法 / 严法 | 写法 | 范围 |
| --- | --- | --- |
| 单步关 | `"guard": false`（或 `"off"`） | 只这一步 |
| 全局关 | `MULTI_AGENT_GUARD=off` | 整个进程 |
| 全局严 | `MULTI_AGENT_GUARD=strict` | 所有步骤：结果非空 + 有列表不许空 + 禁估算词 |

`strict` 之所以要单独一档：它会把"空新闻日"这类合法空结果也判成失败，适合
"宁可误杀不许漏"的场景，不适合日常跑。

---

## 9. 边界

- 验证器只看结构化结果，**判断不了内容真假**。数据是不是真的取回来了，要靠
  `tool_call_id` / `response_hash` 回溯到调用日志；`guard` 只保证"凭证在"。
- 条数下限不是"质量下限"。1000 条里 900 条是垃圾，`guard` 判不出来——那要靠
  `adjudicate` 和 `audit`。
- `min` 引用运行参数时，参数本身要由调用方给定；让模型填 `target_count` 等于没设闸门。