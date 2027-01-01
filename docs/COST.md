# 一次任务到底花多少：帧、字节与 token

> 结论先说：**打洞直连和中继都不消耗 token。** 执行阶段走的是程序之间的 JSON 帧，
> 中间没有 prompt、没有模型调用；全流程里唯一可能经过人或模型的，是开头交换的那一行
> 门票（约 40 字符），或者你显式打开的 `audit_level=llm` 语义审计。

这份文档给出**可以自己跑一遍**的数字，而不是一张截图。

---

## 1. 怎么复现

```bash
python3 scripts/measure_cost.py          # 表格
python3 scripts/measure_cost.py --json   # 机器可读
```

脚本做三件事，场景语义相同（一次请求 + 一次响应，1KB 量级载荷）：

| 场景 | 走什么 | 说明 |
| --- | --- | --- |
| `http` | Hub REST | 从 Worker 注册开始算：注册 + 长轮询取活 + 结果回传 + submit |
| `udp` | 打洞直连 | `HolePuncher` 双端直连，送 1KB |
| `relay` | rendezvous 中继 | 强制走中继（模拟打洞失败） |

计量口径：

- HTTP 按**请求体 + 响应体**的 UTF-8 字节计，不含 TCP/TLS 头、不含 HTTP header；
- UDP 按 `sendto` 的 datagram 计（含 `D:`/`PUNCH ` 前缀），不含 IP/UDP 头（20+8 字节）；
- 帧数按真实 `sendto` 次数计，打洞收尾的控制帧不剔除。

## 2. 本机实测（2026-11-22，loopback）

```
场景      帧数 字节数  说明
http         4   1627  REST 请求+响应（注册+轮询+回传+提交）
udp          1   1026  打洞直连（1024 载荷 + 2 字节 D: 前缀）
relay        3   2892  中继转发（信封 + base64 放大）
执行路径加载的大模型 SDK：无
```

读法：

- 直连一次 1KB 往返就是 **1026 字节**，多一个字节都没有——UDP 上没有 HTTP 头、没有 JSON 之外的东西；
- 中继比直连贵约 2.8 倍，贵在**信封 + base64**（1KB 载荷编成 ~1.4KB 文本再套 JSON），但仍然只是字节，不是 token；
- Hub REST 的 4 次调用是"注册 / 取活 / 回传 / 提交"各一次；调大 `poll_wait` 可减少空轮询次数，不影响正确性。

## 3. token 到底花在哪

| 环节 | 是否经过模型 | 说明 |
| --- | --- | --- |
| 交换门票（`A1\|ip\|port\|port\|id`） | **可能**（人转发 / 模型转发） | 全流程唯一一次，约 40 字符 |
| 打洞与直连收发 | ❌ | UDP JSON 帧，`HolePuncher` / `DirectLink` |
| 中继转发 | ❌ | rendezvous 或 ntfy 中继，程序转发字节 |
| Hub 派活、DB 读写、流水线 | ❌ | REST / TCP / JSON-RPC，纯程序 |
| 审计 L1/L2 | ❌ | 纯本地规则与统计（`assert_no_llm_import()` 兜底） |
| 审计 L3（`audit_level=llm`） | ✅ 显式 | 需要调用方注入 `llm` 回调；默认不启用 |

也就是说：**只要门票到手，后面跑一百个任务和跑一个任务的 token 成本都是 0**；
成本只随"字节"增长，不随"轮次"增长。真正会让账单动的是你自己决定用模型做规划或 L3 审计那几次调用。

## 4. 这些数字不能证明什么

- 不是抓包。脚本统计的是应用层调用（`sendto` / `urlopen`），没有 pcap；
- 不含 TLS。真要走公网且担心窃听，应在 WireGuard / TLS 前置代理上跑，这部分开销本脚本不算；
- 中继场景在本机用 rendezvous 直转模拟；公网 ntfy 中继会多一层 HTTP 封装，字节数更大，但**依然不产生 token**；
- 字节数随载荷线性增长，本表只覆盖 1KB 量级；大结果请自行调 `--json` 观察。

## 5. 顺带修掉的一个真问题

第一次跑这个脚本时直连场景偶发失败，查下去是 `HolePuncher._loop` **没有节流**：
打洞期间每轮循环都补一帧 `PUNCH`，把 socket 打满、丢包，`connect()` 误判超时退回中继。
现在按 `PUNCH_INTERVAL=0.3s` 限速、直连建立后立即停手（见 `multi_agent/nat.py`），
`tests/test_nat.py` 覆盖直连、中继、去重与鉴权。

---

复现命令再贴一次：

```bash
python3 scripts/measure_cost.py --json
python3 -m pytest tests/test_cost.py -q
```

## 6. 跨进程每日账本（模型费用）

框架已有 `observability.cost.UsageLedger`（单次运行内按模型记账）和
`observability.runtime_trace.RuntimeTrace`（单进程落 `runtime_cost.json`）。
但它们不会跨进程累计“今天一共花了多少”。`observability/usage_store.py` 补这一层：

```bash
# llm/chat 自动追加，不需要业务方再写代码
$MULTI_AGENT_USAGE_DIR/usage-YYYY-MM-DD.jsonl

python -m multi_agent.observability.usage_store                 # 今天的 Markdown
python -m multi_agent.observability.usage_store --date 2026-12-16 --json
python -m multi_agent.observability.usage_store --hours 24
```

- 默认目录 `~/.cache/multi-agent/usage/`；用 `MULTI_AGENT_USAGE_DIR` 改。
- 记录字段只有时间、模型、profile、caller、usage、ok/degraded、耗时；
  **不落** `prompt_head` / `response_head`，避免把正文或密钥写进账本。
- 无 usage 的调用只计次数、不计费用；未定价模型按 0 计并进 `missing`。
- 外部检索服务不走框架 `llm/chat` 时，显式上报：

```bash
python -m multi_agent.observability.usage_store record \
  --model deepseek-ai/DeepSeek-V4.1-Flash --caller news-search \
  --prompt-tokens 1200 --completion-tokens 80
```

新闻/判别类 LLM 复核默认走 `detective_fast`（`config/llm.json` 注明 fast 档用于新闻 triage），
不要再默认用 `chat` 档；成本与 `llm/chat` 同一个账本。

注意：账本按**本机文件**累计，跨机器部署时各机各一份；要汇总多机费用，
需要把 `MULTI_AGENT_USAGE_DIR` 指到共享存储，或后续把 usage 流经 DBManager 汇总。

## 7. 按项目归属（DSH 会话 / 开发单独一类）

DSH 托管的 Agent 调用不经过框架 `usage_store`，但同样花钱。归属口径由父类统一：
`Project` 声明两个类属性，`Project.usage_summary(since, until)` 直接返回本项目自己的
DSH 会话用量（见 `observability/project_usage.py`）。

```python
from multi_agent.projects.base import Project


class MyProject(Project):
    name = "my-project"
    usage_presets = ("my-preset",)       # DSH agent preset
    usage_markers = ("MyProject",)       # DSH 定时任务标题/提示词里的项目标记
    roles = [...]                        # 其余声明照旧
```

- 项目自己的会话 = 上述 preset 会话 + 标题/提示词命中 marker 的定时任务**实际投递到的**
  会话（`target` / `deliveryHistory.targetSessionId`）。
- 定时任务的 `involvedSessionIds` 是创建任务时的聊天会话，归「开发/其他」，不归项目。
- 不属于任何项目的会话（开发、QQ、standard、其他 preset）统一进 `dev` 桶，不计入任何项目。
- 一次扫描看全站项目拆分（不传 `--all-projects` 时只列声明了归属口径或有用量的）：

```bash
python -m multi_agent.observability.project_usage --date 2026-12-18
python -m multi_agent.observability.project_usage --date 2026-12-18 --json
python -m multi_agent.observability.project_usage --sessions /data/dsh/sessions --tz Asia/Shanghai
```

- 读 `$DSH_HOME/sessions`（或 `DSH_SESSIONS_DIR`）下的 session 日志，只取 provider-reported
  usage 的 token 数与模型，不读消息正文；解析脚本 `observability/dsh_usage.mjs` 需要 node。
- 父类只统计 DSH 会话；框架 `llm/chat` 的跨进程账本仍是 `usage_store`（见第 6 节），
  应用层如需相加可分别取数。

## 8. 启动预算与省钱档（budget）

`observability/budget.py` 在**启动时**回答「今天用了多少、还剩多少、要不要省钱」，并在每次
`llm/chat` 前自动挂钩（读进程内缓存快照，不联网）：

```bash
python -m multi_agent.cli budget-status            # 当前模式、今日用量、剩余、降档计划
python -m multi_agent.cli budget-status --balance  # 另联网查供应商账户余额（可选）
python -m multi_agent.observability.budget --json  # 等价入口（scripts 里直接用）
```

模式由 `config/llm.json` 的 `budget` 块决定（`day_token_limit` / `day_cost_limit` 填 0 = 不设上限，
只报告不拦调用）：

| 模式 | 触发 | 行为 |
| --- | --- | --- |
| `normal` | 剩余比例 > `economy_ratio`（默认 0.3） | 不改档 |
| `economy` | 剩余比例 ≤ `economy_ratio` | `economy_map`：`debate`/`planner` → `detective_deep` |
| `critical` | 剩余比例 ≤ `critical_ratio`（默认 0.1）或已用超上限 | `critical_map` 再降（`debate`/`planner`/`detective_deep` → `detective_fast` 免费档），`critical_skip`（`logger`/`judge`/`test_plan`）直接不调 → 返回 `degraded=True`，调用方按既有规则降级 |

- 口径：用量来自第 6 节的每日账本（真实 usage）；上限可用环境变量
  `MULTI_AGENT_BUDGET_TOKEN_LIMIT` / `MULTI_AGENT_BUDGET_COST_LIMIT` 覆盖；
  `MULTI_AGENT_BUDGET_MODE=normal|economy|critical` 可强制模式（调试/测试），
  `MULTI_AGENT_BUDGET_DISABLE=1` 关闭路由。
- 单次调用可传 `params.budget_exempt=true` 豁免（最高优先级调用用）。
- 供应商余额（SiliconFlow `/v1/user/info`、DeepSeek `/user/balance`）只在
  `budget-status --balance` / `probe_balance()` 时联网查，失败返回 None 不编数；
  换算的「约还能用多少 token」按 `reference_model` 的输入单价粗估，只是量级参考。
- `llm/chat` 的返回与账本记录带 `profile_requested` / `budget_mode` / `budget_action`，
  能看出这次调用有没有被降档。
