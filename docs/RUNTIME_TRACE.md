# 通用运行追踪：调用图 / 模型调用 / 费用

> 结论先说：这些是**框架能力**，不是某个应用或某个业务包的私事。

## 1. 为什么在框架层

| 层 | 放什么 | 不放什么 |
|---|---|---|
| 框架 `multi_agent` | 通用运行时追踪、LLM usage 记录、费用账本/定价、`atexit` 出图、AgentRuntime 能力调用记录 | 某个研究的角色名、某个产业链的金额口径 |
| 应用 `ResearchLab` / `ChainScope` / `BalanceAI` | 角色表、pipeline、业务 handler、业务报告；启动追踪；如果绕过框架 LLM 层，自己调 `record_model_call` | 通用 profiler/费用算法；不要把每个应用各写一份 |
| 业务金额（如 `ChainScope/chain_money_map`） | 业务金额图留在应用 | 模型 token 费用不是业务金额，不能混进同一张金额图 |

`FlowTrace`（`observability/flow.py`）原本只在 `trade_agent.py` 里手工构造；
`UsageLedger`（`observability/cost.py`）原来只在 `trade_agent.py` 里手工汇总；
`pipeline_map` 只有 Coordinator 在 Hub 模式结束时画。应用没有通用入口时，就不会有
模型调用/费用图。**不是图坏了，是之前根本没有通用的接线。**

## 2. 新入口

```python
from multi_agent.observability.runtime_trace import start

# 应用启动时调用一次；退出时 atexit 自动落盘
start(
    "/path/to/runtime",                 # 输出目录
    title="ResearchLab 研究运行",
    app="ResearchLab",
    include_prefixes=("ResearchLab", "multi_agent.frameworks"),
    profile=True,                       # 是否记录函数调用（默认 True）
)
```

框架会自动：
- `integrations/llm.py` 的 `chat()` → usage sink；
- `AgentRuntime._handle` → 每次 capability/action 调用；
- `atexit` → 程序退出时写报告/图，不用模型“记着”写。

如果应用绕过框架 LLM 层（如 ResearchLab 自己的 `llm.ask`），调用
`multi_agent.observability.runtime_trace.record_model_call({...})` 即可进入同一份费用账。

## 3. 产物

目录下每个进程退出时生成：

| 文件 | 内容 |
|---|---|
| `runtime_report.md` | 模型调用表、费用、Agent 动作、函数调用排行 |
| `runtime_trace.json` | 汇总（函数/边/模型调用/费用） |
| `runtime_calls.json` | 完整函数调用记录 |
| `runtime_model_calls.json` | 模型、caller/profile、tokens、耗时、prompt/response 摘要 |
| `runtime_cost.json` | `UsageLedger.summary()` |
| `runtime_call_graph.png` | 顶层调用关系图 |
| `runtime_cost.png` | 按模型/caller 的费用图（有 matplotlib 时） |

`.png` 是可选能力；没装 matplotlib 时报告/JSON 仍会写。

## 4. 应用接入现状

- **ResearchLab**：`run._local` / `run._hub` 启动框架追踪；自己的 `trace_flow` 继续负责
  “猜测官 / MCTS / 角色流水线”详细图。两套 profiler 会链式共存，不抢。
- **ChainScope**：`run.py` 启动框架追踪（`profile=True`），模型调用走框架
  `llm.chat`，自动进费用账；业务 `chain_money_map.png` 仍然只画业务金额。
- **BalanceAI**：没有模型调用；只要走 `AgentRuntime` 并在 `__init__`/CLI 启动追踪，
  能力调用就会记录；目前没有默认启动，以免没有输出目录的脚本到处写文件。

## 5. 模型费用口径

- token 用端点回包的真实 `usage`；金额用 `config/llm.json` 的 `pricing.models`。
- 缺价格标“未定价”，不编价格。
- DeepSeek-R1 的单价（硅基流动，2026-12-15 抄录）：输入 4 / 缓存命中 0.4 /
  输出 16 元每百万 token。
- `UsageLedger` 同时保留缓存命中、每模型/caller 分账。

## 6. 调试入口

目前通过应用启动 `start()`；也可以在应用 CLI 加一个 `--trace` 参数，把它接到
`start()`。哪个应用要默认开启，就改应用入口；框架不改业务。直接看产物：
`runtime_report.md`、`runtime_model_calls.json`、`runtime_cost.json`。
