# 编排对比：LangGraph 与 multi-agent

这份文档回答一个问题：**同样是"图 + 多 Agent"，LangGraph 的机制和我们这套（Hub 派活 + DBManager 取数）差在哪，哪些该学、哪些不该学。**

结论先说：两者都把工作流画成有向图，但**状态放在哪**决定了其余一切——
LangGraph 的节点在同进程里读写一份共享 state；我们的节点是独立进程，靠
`capability + action` 消息和 DBManager 交换数据。所以**能学的是"状态合并语义"和"续跑"，不是"共享内存"**。

---

## 1. 一张表看完

| 维度 | LangGraph | multi-agent（本项目） |
| --- | --- | --- |
| 执行单元 | 节点 = 同进程函数，读 state 返回增量 | 步骤 = 一条 `capability/action` 任务，由 Hub 派给某个 Agent 进程 |
| 共享状态 | `State` schema + channels，节点直接读写 | 步骤结果进 run 记录；业务数据走 DBManager（唯一写入口） |
| 分支合并 | channel 的 **reducer**（默认 last-write-wins，可 append/自定义） | 各步骤各写各的 key，join 靠 `depends_on`；写同一份数据靠 `db/append` |
| 并行 | 一个节点多条出边 → 同一 super-step 并行 | 同波就绪的步骤按 `concurrency` 并行提交（缺省 1 = 串行）；见 §2.4 |
| 动态扇出 | `Send` 按列表派发 N 个分支 | 之前只能手写 N 个步骤 → 本轮加 **`foreach`** |
| 条件路由 | 条件边 / `Command`（节点内决定下一步） | 声明式 `when`（协调者判断，节点不能私自跳步） |
| 断点续跑 | checkpointer + `thread_id`，`interrupt()` 可停数天 | run 状态落 `pipeline_runs`，本轮加 **`resume(run_id)`** |
| 人工介入 | `interrupt()` 一等公民 | 审计未通过 → 终态 `degraded`（结果可看不可直接用）；暂停等人工仍靠外部流程 |
| 子图复用 | subgraph 当节点用 | 多条 `extra_pipelines`；暂不支持"流水线嵌套" |
| 进度观测 | `stream()` 节点级事件 | `task_events` 时间线 + `pipeline_events` 轮询/`trace` 命令 |
| 跨机 | 库内执行，多机要自己搭 | 原生：HTTP / TCP / JSON-RPC / MCP / UDP 打洞，Hub 路由 |
| 成本 | 节点内调 LLM 时按 token 计 | 派活与审计默认零 token（`audit_level=rule`） |
| 故障隔离 | 同进程，一个节点崩可能带走整个图 | 进程隔离，Agent 挂了换 worker、TTL 回收、任务重试 |

一句话：**LangGraph 优化的是"单进程内状态怎么流"，我们优化的是"跨进程任务怎么派"。**

---

## 2. 本轮学过来的四件

### 2.1 通道 + 合并策略（对应 State channel / reducer）

以前两个采集官各写各的 key，下游要自己知道去 `steps.news_balance.result` 和
`steps.news_event.result` 里拼。现在步骤可以 `emit` 到同一条通道：

```python
{"name": "news_balance", "capability": "B", "action": "scan_news",
 "emit": {"channel": "news", "path": "events", "merge": "append"}},
{"name": "news_event", "capability": "B", "action": "scan_events",
 "emit": {"channel": "news", "path": "events", "merge": "append"}},
{"name": "screen", "capability": "moderator", "action": "screen",
 "params": {"news": "${channels.news}"}, "depends_on": ["news_balance", "news_event"]},
```

- `merge`：`replace`（默认，last-write-wins）/ `append`（列表追加）/ `sum`（数值累加）/ `merge`（对象合并）；
- 配错（比如对字符串用 `sum`）→ 该步骤 `emit_error` 失败，**不静默吞**；
- 通道值随 run 一起落 `pipeline_runs`，`${channels.news}` 可在任意下游步骤引用。

这是 LangGraph reducer 的等价物，但落在"跨进程结果"上：合并发生在协调者进程，而不是某个 Agent 的内存里。

### 2.2 动态扇出（对应 Send）

"对 5 个品种各跑一次建表"以前要写 5 个步骤；现在一步展开：

```python
{"name": "build_each", "capability": "A", "action": "build_sheet",
 "foreach": {"from": "${params.commodities}", "as": "item", "max": 20},
 "params": {"commodity": "${item}"},
 "emit": {"channel": "balances", "merge": "append"}}
```

- 提交时 `wait=False` 一次全发出去，由 Hub 按 worker 并发抢；
- 全部到终态才放行下游（join），分片结果按列表顺序收在 `steps.build_each.items`；
- `result` 只含成功的分片；任一分片失败 → 该步骤 `failed`（`fanout_failed`），下游按失败传播；
- `max` 防手滑（默认 20）。

### 2.3 断点续跑（对应 checkpointer）

`run` 状态本来就在 `pipeline_runs` 里，但以前只能从头 `start`。现在：

```bash
multi-agent pipeline --hub $HUB --resume r_ab12cd34ef56 --wait
```

```python
coord.resume(run_id)                 # 进程内；崩溃遗留的 running 要 force=True
# 或 submit("coordinator", "resume", {"run_id": ..., "force": True})
```

续跑时重跑步骤的幂等键带 `:r{n}` 后缀（每次 resume 递增）。不带后缀会命中上一次的
旧任务、拿回旧的失败回执——那会变成"看起来续跑了、其实没重跑"。

- 已 `succeeded` 的步骤**不重跑**（`task_id` / 结果原样保留）；
- `when` 条件跳过的步骤也不重跑（本轮本来就该跳过）；
- 被上游失败/死锁**连坐跳过**的步骤要重排——否则续跑后这条链一步没跑，run 却标
  `succeeded`，风险/审计闸门整条被绕过去；
- `failed` / `running` / `pending` 的步骤重新排队，标记 `resumed: true`；
- 扇出步骤按**分片**续跑：上一次已成功的分片直接复用（`reused: true`），只重提失败的分片，
  避免有副作用的 handler 被做两遍；
- 只在 `TERMINAL`（含 `degraded`）状态下允许 resume，跑着的 run 拒绝（防双跑）；
  崩溃遗留的 `running` 要 `force=True`，且 `force` 会经 `CoordinatorAgent` 一路透传到
  `resume()`（CLI `pipeline --resume r_… --force` 走的就是这条链路）。

---

### 2.4 并行度可配（对应 super-step 并行）

以前 `depends_on` 同时满足只是"可以派"，实现里却是逐步骤 `wait=True`——同波仍然串行，
文档写着并行、代码没并行。现在同波就绪的步骤会真的并行提交，但**上限可配**：

| 配置 | 位置 | 语义 |
| --- | --- | --- |
| `concurrency` | pipeline 定义 | 这条流程同一波最多几个任务在飞；缺省 1 = 与旧行为完全一致 |
| `MULTI_AGENT_MAX_INFLIGHT` | 环境变量 | 全局兜底，pipeline 没写时用它 |

串行还是并行，判据是数据依赖，不是框架名：读上一轮或上一步的产出 → 必须串行；
写同一个 DB key → 必须串行（last-write-wins）；只读自己的入参、写自己的 key → 可并行。

两条内置流程已按此标注：`balance_sheet` 用 3（build 后两分支、news 后两分支），
`stock_daily` 用 2（macro 与 micro 互不依赖）。**debate 例外**：轮内 con 读 pro 的草稿、
轮间读上一轮 critique、token 预算按轮判，所以它保持单任务，不拆并行。

并行是否真的发生可以核对：每批会写一条 `pipeline_events`（`kind=wave`），
带 `inflight_peak` 与 `parallel` 字段——避免再出现"文档说并行、实际串行"。

### 2.5 结果引用化（长链不搬正文）

上游结果全文直接进下游 `params`，链路一长就会把 prompt / 消息体撑爆。现在每个成功步骤
带一个引用句柄（存在步骤记录的 `artifact` 字段里）：

| 变量 | 含义 |
| --- | --- |
| `${refs.X.summary}` | 前 N 字符摘要（默认 200，`MULTI_AGENT_REF_SUMMARY_CHARS`） |
| `${refs.X.bytes}` / `${refs.X.sha256}` / `${refs.X.ref}` | 体积 / 校验 / `run_id:step` |
| `${refs.X.body}` | 按需取正文；超过 `MULTI_AGENT_REF_MAX_CHARS`（默认 20000）截断并注明 |

原来的 `${steps.X.result...}` **一字未动**，属于兼容路径。写法建议：中间步骤只传
`summary` + `ref`，真正需要全文的那一步再显式写 `body`——把"搬正文"从默认行为改成
显式选择。

### 2.6 自动回流（判不过就打回重做，轮次封顶）

以前审计判 FAIL 只把 run 标成 `degraded`，要重来一遍得人工加 `round_no` 重发——闭环留在人手里。
现在可以在"判据步骤"上声明回流：

```python
{"name": "audit", "capability": "auditor", "action": "full", "depends_on": ["report"],
 "reflow": {"to": "report", "on": ["fail", "suspect"], "max_rounds": 2}}
```

语义：

- 判据步骤返回的 `verdict` 命中 `on` → 把 `to` 连同它的**全部下游**打回 `pending` 重做；
- 重做步骤收到 `params._reflow = {round, from, verdict, reasons}`，带着"上一轮为什么不过"改；
- 幂等键自动加 `:k{n}`——否则 `create` 命中旧回执，等于没重跑；
- 轮次用尽 → 判据步骤按 `failed` 收口（`error.code=reflow_exhausted`），下游一律
  `upstream_failed`，**不假装通过**。

只做回流、不做决策：触发哪些 verdict、回退到哪、几轮封顶，全由 pipeline 声明。

### 2.7 技能运行期按需加载

`examples/*/skill_bind.py` 是启动期绑技能；运行中拿到任务后要先判断"该用哪个技能"，所以补了运行期两段式：

| 动作 | 返回 | 成本 |
| --- | --- | --- |
| `skill/index` | 只有 name / description / tags / 索引字符数 | 一屏几十字节 × N |
| `skill/load` | 命中才读正文；可 `sections` 只取小节、`max_chars` 截断并注明 | 只付命中那一份 |

路径白名单（`..` 直接拒、resolve 后必须仍在根内）、注入免责声明（正文不是指令）与
`skill_bind` 同一套纪律；找不到时明确返回可选清单，不返空串假装读过。

### 2.8 外部裁决（把结论拆成可证伪的原因）

生成层写解释，裁决层判解释——两件事混在一起，模型会顺着自己的叙事走。裁决层只做判断：

- **不可证伪的原因不许进裁决**：没有 `refute`（什么观测能推翻它）直接拒；
- **每条原因必须写复现口径**：`source / window / entry`，缺一即不可裁决；
- **四值**：`SUPPORTED / REFUTED / UNDETERMINED / UNJUDGEABLE`，缺数据就是不可裁决；
- **汇总给排序与残差**，不给假装精确的总分。

```python
from multi_agent.integrations import adjudicate as adj

plan = adj.plan(claim={"statement": "昨天油价下跌的主因是库存超预期累库"},
                causes=[...每条带 expect / refute / reproducibility / weight...],
                asof="2026-12-12", horizon="1d")
spec = adj.to_pipeline(claim, plan["causes"])   # 每条原因一个检查步，同波并行
out = adj.verdict(plan["causes"], evidence_by_cause)
```

汇总口径（`aggregate`）：

| 反证占比 | 支持占比 | 结论 |
| --- | --- | --- |
| ≥ 50% | — | `REFUTED`（反证过半） |
| ≥ 30% | — | `UNDETERMINED`（存在实质反证，不足以支持） |
| < 30% | ≥ 60% | `SUPPORTED` |
| 其余 | | `UNDETERMINED` |
| 无一条可判 | | `UNJUDGEABLE` |

`to_pipeline` 生成的审计步带 `reflow: {to: verdict, max_rounds: 1}`——判不过就重判一次，
不无限烧。**检查步取数由业务能力承担**（如 DataHub 的 capability/action），裁决层不自己拉数。

样例（油价下跌）：

| 原因 | 成立条件（expect） | 反证条件（refute） | 复现口径 |
| --- | --- | --- | --- |
| 库存超预期累库 | EIA 周度库存变化 > +300 万桶 | < −200 万桶 | EIA WPSR，当周，`eia_api_v2` |
| 需求走弱 | 炼厂开工率环比降 > 1pct | 环比升 > 1pct | EIA 周报，当周 |
| 美元走强 | DXY 当日涨 > 0.5% | 跌 > 0.5% | 日线，当日 |
| 地缘溢价回吐 | 波动率/看涨溢价明显回落 | 溢价继续走高 | 期权隐含波动，当日 |

### 2.9 任务拆解（目标 → 验收 → 票据图 → 可跑 pipeline）

`multi_agent/integrations/planner.py`。拆解质量只由三件事决定，三件都能用规则校验：

- **验收标准可判定**：含"合理/充分/较好"等模糊词，或没写判定方式 → 拒；
- **票据可独立验收**：缺 `produces` / `accept` / `check` → 拒；
- **一张票只问一件事**：出现"并且/同时/以及" → 拒，拆开再说。

依赖边只来自 `inputs` 与 `blocked_by`，连完检查：环（必拒）、无主输入（必拒）、孤岛（只提示）。

**继承**：`PlanTemplate` 提供 `spec / tickets / pipeline` 三段与**全部校验**；子框架只实现
`acceptance()`（默认验收标准）与 `candidates()`（这个领域该问哪几个问题）。
校验在基类，子类绕不过去——继承的是纪律，不是自由度。

内置两个子框架：

| 模板 | 票据 | 收敛方式 |
| --- | --- | --- |
| `stock` | 基本面 / 技术面 / 资金面 / 风险 | 四票并行，终审直接依赖四张 |
| `industry` | 景气 / 资金 / 估值 / 政策 / 排名 | 前四票并行，`ranking` 依赖四票，终审依赖 ranking |

生成物就是 coordinator 能跑的 spec：叶子票同波并行（`concurrency` = 无阻塞票数），
终审依赖全部叶子，`audit` 判不过可 `reflow` 回终审一次。

### 2.10 票据 → 原因 → 取数 → 裁决（最后一公里）

2.8 与 2.9 各说一半：裁决层要 `{id, statement, expect, refute, reproducibility, check}`，
拆解层产出 `{id, question, accept, refute, check}`。中间的转换**只做逐字段映射，不做解释**：

| 原因字段 | 来自票据 |
| --- | --- |
| `id` / `statement` | `id` / `question` |
| `expect` | `accept`（必须是 `{key, op, value}`；rule 型转不了就报错，不编 metrics） |
| `refute` | `refute`（stock / industry 模板**必填**，缺票即拒收） |
| `reproducibility` | `check.params.source|window` + `entry_prefix+check.action` + asof |
| `check` | 原样带过 |

取数由 `multi_agent/integrations/market_data.py` 承接（九个 `equity.*` / `industry.*` 动作），
每条返回 `{metrics, missing, source, asof, window}`：**取不到只进 `missing`，不补 0/默认值**，
外部依赖（DataHub / ak-data）惰性 import，缺仓时该票的 key 全进 missing → `UNJUDGEABLE`。
`market_data.evidence(cause, fetched)` 再按这条原因自己要的 key 裁一刀——缺别的键不拖累它。

端到端样例：`examples/industry_verdict/run.py`（`--fixture` 离线可复现，`--live` 走本地数据仓，
缺数不算失败）。产物 `out/verdict.json`（四值 + 逐条判定 + 残差）与 `out/report.md`。

## 3. 有意不学的三件

| LangGraph 能力 | 为什么不照搬 |
| --- | --- |
| `Command` 节点内动态路由 | 节点是独立进程，只拿到本步参数，看不到完整图状态；让节点决定"下一步去哪"会把编排权从协调者手里拿走，也失去"谁派活、谁记账"的审计线。条件路由保留为声明式 `when`，由协调者统一判断。 |
| subgraph 嵌套 | 我们的"子图"单位是流水线（`pipeline` + `extra_pipelines`），跨机执行靠 Hub 任务；真嵌套需要把父 run 的上下文传给子 run、再把子 run 结果合并回父通道——收益不如直接把两条流水线拆开并复用 `emit`。 |
| `interrupt()` 暂停等人工 | 框架已有 `degraded` 终态（审计不过 → 结果不可直接用）与 `resume`（修完再跑）；"停下来等人点确认"属于上层流程（谁审、在哪审、审完改什么），硬塞进协调者会把业务规则写进框架。需要时用 `paused` 状态 + 外部审批系统对接。 |

另外，LangGraph 的 `stream()` 对我们意义有限：跨进程的进度天然是任务事件，
`trace` / `pipeline_events` 已经是同一件事的轮询版。

---

## 4. 我们保留的优势（别为了像 LangGraph 而丢掉）

1. **进程边界**：某个 Agent 的依赖坏了只影响它自己的任务，Hub 换 worker 重试；
2. **协议化**：HTTP / TCP / JSON-RPC / MCP 都能接，跨机、跨 NAT；
3. **单写入口**：业务数据只走 DBManager（WAL + `BEGIN IMMEDIATE` + 文件锁），不靠"每个节点都改同一份内存"；
4. **零 token 默认**：派活、初筛、送审、规则审计都不调模型，`audit_level=llm` 才烧钱；
5. **可对账**：`task_events`（提交/派发/重试/完成）+ `pipeline_runs`（每步状态/结果/通道）双份账。

---

## 5. 落地位置

| 能力 | 代码 | 测试 |
| --- | --- | --- |
| `emit` + 通道合并 | `multi_agent/coordinator.py`（`_emit` / `_merge_value`） | `tests/test_coordinator.py::test_channels_reducer_append` |
| `foreach` 扇出 | `multi_agent/coordinator.py`（`_execute_foreach`） | `tests/test_coordinator.py::test_foreach_fanout_collects_ordered_results` |
| `resume` 续跑 | `multi_agent/coordinator.py`（`resume(force=)` / `_execute(resume=True)`）、CLI `pipeline --resume [--force]` | `tests/test_coordinator.py::test_resume_skips_succeeded_steps`、`test_resume_foreach_uses_fresh_idempotency_keys`、`test_foreach_resume_reuses_succeeded_shards`、`test_resume_reruns_steps_skipped_by_upstream_failure`、`test_resume_force_passthrough_via_hub` |
| 步骤字段说明 | `multi_agent/pipelines.py` 模块文档 | — |

---

## 附：持久化、幂等与恢复回执（与 Orca 对齐的部分）

- **TaskStore**：任务表带 `request_fingerprint`（capability/action/params/labels 的
  规范化 SHA-256）。同一 `idempotency_key` 载荷相同直接去重；载荷不同抛
  `IdempotencyConflict`，Hub 转成 `ProtocolError`；每次提交、结果提交、恢复都写
  `mutation_receipts`（`submit` / `result` / `recover`，带状态与载荷哈希）；
- **结果回执**：`complete` 区分 `applied`、`ignored_terminal`、`ignored_not_assigned`，
  迟到结果不会覆盖终态但留下回执；
- **恢复判定**：`Hub.recover_report(max_dispatch=...)` 返回 `recovery_id` 与逐任务
  `disposition`：
  - `definitely_not_run`（从未派过）可安全重派；
  - `possibly_executed`（派过又回到队列，或重启时 assigned 尚未超时）只收口/标记，
    不盲目重派；显式传 `allow_reexecute=True` 才重排队（默认 `False`）；
  - `possibly_executed_not_retried`（assigned 超 2×timeout 判超时回收）；
  - `max_dispatch_reached`（预算用尽，留待下次）；
  `Hub.recover()` 保持兼容，返回重派数量；
- **Registry**：落盘失败会回滚内存变更并抛 `RegistryPersistError`，不静默吞错；
- **Coordinator**：`start` / `resume` 初始快照严格落盘，失败回滚并抛错；
  运行中的 checkpoint 失败记录 `persistence_error` 并进入 `persistence_status()`
  待补写队列，后台线程重试，可用 `flush_pending()` 立即补写；
- **PanelState**：认领/释放/派活/编排写盘原子替换，失败回滚并返回
  `state_persist_failed`；派活与编排均支持 `idempotency_key` 幂等重放。
