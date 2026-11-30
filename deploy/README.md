# 部署与接入（detective_panel 多席评议）

本目录只放**部署文档与环境模板**。可运行的示例/用例在 `examples/`（`examples/detective_panel/`、`examples/news_adapters/` 等），
按约定**不进部署目录**：部署目录回答“怎么装、怎么配、怎么起、怎么接”，示例回答“怎么写一个自己的实现”。

内容导航：

1. 部署形态
2. 环境与安装
3. 三步起一局（最小可用）
4. 模型端点
5. 起常驻 panel
6. 接 DSH / 外部 MCP
7. 配置项
8. 取数契约（新闻 / 行情 / 日历）
9. 角色知识库与 RAG 接法
10. 产物与出图
11. 密钥与脱敏
12. 排错速查
13. 部署验收清单

---

## 1. 部署形态

| 形态 | 入口 | 适合 |
|---|---|---|
| 一次性跑一局（进程内起 Hub + worker） | `examples/detective_panel/run_once.py` / `run_topic.py` | 手机、CI、只想拿报告 |
| 常驻 panel + MCP | `examples/detective_panel/start_panel.sh` → `multi-agent mcp-server` | DSH 等外部 Agent 反复调用 |
| 交易链路（事件官→新闻→评议→报告） | `trade_agent.py` | 每个交易日自动跑 |

三种形态共用同一份 `config/detective_panel.json` 与同一套模型配置，切换不用改代码。

## 2. 环境与安装

- Python **>=3.9**（`pyproject.toml` 的 `requires-python`）
- 核心包**零第三方依赖**；只有出消息图需要 Pillow（可选 extra）

```bash
git clone https://github.com/baizhiwei9/multi-agent.git
cd multi-agent
python -m pip install -e ".[flow]"     # 装核心 + pillow；不出图可只用 -e .
python -m pytest -q                    # 自带测试，685 条左右
```

运行时文件全部落在本机（Hub 的 `hub.db`、报告输出目录），**不依赖云盘共享路径**；跨机协作只走 Hub 的 HTTP 出站连接（见 `docs/DEPLOYMENT.md`）。

## 3. 三步起一局（最小可用）

```bash
# ① 不配模型也能跑（发言会标“【模拟·未配模型】”，只验链路）
python examples/detective_panel/run_once.py --topic "国常会后A股是否开始构筑底部" \
  --keywords "国常会,资本市场,A股" --rounds 3

# ② 一句话入口：关键词自己切、新闻自己取、报告落盘
python examples/detective_panel/run_topic.py "国常会后A股是否开始构筑底部" \
  --since "2026-11-27 00:00" --events --horizon 7

# ③ 交易链路：事件官 + 行情注入 + 新闻评估 + 分发 + 辩论 + 审计 + 报告
python trade_agent.py --date 2026-11-27 --topic "国常会后 A 股是否开始构筑底部" \
  --keywords "国常会,资本市场,A股,流动性" --analysts 宏观,AI \
  --market-json /tmp/market.json --out-dir trade_out
```

产物：`<out-dir>/trade_report.md`、`flow.jpg`、`flow_trace.json`、`event_scan.json`、`trade_result.json`。

## 4. 模型端点

两种配法，任选一种；**不配就是模拟模式**（不会烧 token，也不会假装跑过）。

**A. 环境变量（最省事）**

```bash
export LLM_URL=https://api.deepseek.com/v1/chat/completions
export LLM_MODEL=deepseek-chat
export LLM_TOKEN=sk-...            # 只放环境变量或 config/llm.local.json，不要提交
```

**B. 配置文件**

- 主配置：`config/llm.json`（只放 `${ENV:LLM_TOKEN}` 占位）
- 本地覆盖：`config/llm.local.json`（已 gitignore），可覆盖任意字段
- `MULTI_AGENT_LLM_CONFIG` 可指向另一份配置

模型档位（按角色分，`project.py` 里的 `profile`）：

| profile | 谁用 | 建议 |
|---|---|---|
| `detective_fast` | 分析师席位 | 便宜的快模型 |
| `detective_deep` | 质询方、反方 | 思考型模型 |
| `judge_pro` | 经理、审计 | 收口用，调用次数少 |

起 panel 前的自检会打印每个档位“就绪/未配置、来源=config/env”，不确认就别怪报告是模拟的。

## 5. 起常驻 panel

```bash
PANEL_TOKEN=dsktok DETECTIVES=6 bash examples/detective_panel/start_panel.sh
```

- `PANEL_TOKEN`：Hub 鉴权 token，调用方要带同一个（`trade_agent --token`）
- `DETECTIVES`：并发 worker 数，按“同时要跑几个席位”给，一般等于上场人数
- 默认监听 `127.0.0.1:8787`；对外暴露需自行加反向代理与 TLS
- 启动日志末尾会打印可用 tool 列表（`analyst_macro__brief`、`audit__review`、`debate__run` …）

## 6. 接 DSH / 外部 MCP

panel 起来后，任何 MCP 客户端（含 DSH 的 `dsh-mcp-connector`）都能接：

```json
{
  "mcpServers": {
    "detective-panel": {
      "command": "python",
      "args": ["-m", "multi_agent.cli", "mcp-server",
               "--hub", "http://127.0.0.1:8787", "--token", "dsktok"],
      "env": {}
    }
  }
}
```

要点：

- tool 名规则是 `capability__action`（如 `analyst_macro__brief`、`supervisor__verdict`）；
- **`inputSchema` 为空**（框架不做 JSON Schema 推导），调用方必须原样传参数，不能指望客户端自动补；
- 参数口径以 `panel_params()` 为准：`topic` / `participants[]`（每项含 `capability`+`action`）/ `max_rounds` / `judge` / `context.models`；
- 轮数字段叫 `max_rounds`，不是 `rounds`。

### 6.1 一个 Agent 一个角色（多 Agent 各说各的）

DSH 里通常不是一个 Agent 总控，而是若干 Agent 各扮一个角色。给每个 `mcp-server`
加 `--role`（可重复）即可：**它只看得见白名单里的 tool**，看不见也就调不动别人的席位。

```json
{
  "mcpServers": {
    "panel-bull_policy": {
      "command": "python",
      "args": ["-m", "multi_agent.cli", "mcp-server",
               "--hub", "http://127.0.0.1:8787", "--token", "dsktok",
               "--role", "bull_policy", "--role", "roundtable"]
    },
    "panel-supervisor": {
      "command": "python",
      "args": ["-m", "multi_agent.cli", "mcp-server",
               "--hub", "http://127.0.0.1:8787", "--token", "dsktok",
               "--role", "supervisor", "--role", "roundtable"]
    }
  }
}
```

`roundtable` 是**公共台账**，每个 Agent 都挂一份，用来交换发言：

| tool | 作用 |
|---|---|
| `roundtable__post` | 贴一条发言（`topic` + `text`；一个 server 只挂一个自有角色时 `role` 可省，自动用那个角色） |
| `roundtable__read` | 按 `seq` 增量读发言（传上次的 `next_since`），别的角色的发言在这里看得见 |
| `roundtable__state` | 看当前轮次、本轮谁说过、还差谁（传 `roles` 清单） |

要点：

- 白名单不只是「看得见什么」：它同时注入 `_server_roles`，`roundtable__post` 据此
  拒绝「替别人发言」——否则多 Agent 辩论可以自己给自己捧场；
- 发言内容仍由各角色自己的 tool 生成（`bull_policy__argue` 等，可传 `params.transcript`
  把圆桌上的前文带进去），`roundtable` 只负责存与读，**不生成观点**；
- `serve_panel.py` 启动时会按角色逐个打印 MCP 配置，照抄即可，不用手写 `--role`。

### 6.2 协调者模式：由 MCP server 分配角色（推荐）

6.1 的角色是启动时写死的，外层编排器（Harness）没法「告诉」某个 sub agent 该扮谁。
用 `--coordinator` 改成协调者模式：工具表固定 6 条 `panel__*`，sub agent 先领角色再发言。

```json
{
  "mcpServers": {
    "panel-coordinator": {
      "command": "python",
      "args": ["-m", "multi_agent.cli", "mcp-server",
               "--hub", "http://127.0.0.1:8787", "--token", "dsktok",
               "--coordinator", "--name", "agent-1",
               "--role", "bull_policy", "--role", "bear_valuation", "--role", "supervisor"]
    }
  }
}
```

- `--coordinator`：只暴露 `panel__*`，**不直接暴露角色工具**——绕过协调者直接调席位会被判未知工具；
- `--role` 在这是**角色池**：这局只允许领这几个（不写就允许领 Hub 上全部角色，容易把 news/report 也领走）；
- 多个 sub agent 共享 `PANEL_CLAIM_DB`（默认 `~/.cache/multi-agent/panel_coordinator.db`），
  角色占用与发言都落这张 SQLite，所以**不会两个人抢同一个席位**。

| tool | 作用 |
|---|---|
| `panel__roster` | 角色清单：每个角色的动作、谁被领了、还剩哪些 |
| `panel__claim` | 领角色（`capability` 可省；省了由协调者按顺序分配空闲角色） |
| `panel__speak` | 用领到的角色发言：`topic` 必填，其余参数透传给该角色（可带 `transcript`） |
| `panel__read` | 读圆桌：`topic` + `since`（传上次的 `next_since`）/ `limit` |
| `panel__state` | 当前谁说过、还差谁（`roles` 传角色清单） |
| `panel__release` | 释放角色（`capability` 可省=释放自己全部） |

一次讨论的流程：

```
sub agent 1 ─┐                    ┌─ roster/claim  → 各领一个角色
sub agent 2 ─┼→ mcp-server(协调者) ┼─ speak         → 提交给 Hub 的该角色 worker 执行
sub agent 3 ─┘                    └─ read/state    → 读别人说过什么、还差谁
```

要点：**协调者不持有模型 Key、不生成观点**——发言仍由 Hub 上的 worker 执行；
协调者只负责「用谁的身份、发到哪张桌子」，以及拒绝抢占。

## 7. 配置项

### 7.1 `config/detective_panel.json`

```json
{
  "analysts": [{"id": "analyst_macro", "name": "宏观", "sector": "宏观（上证指数）",
                "etf": "sh000001", "keywords": ["国常会","降准"], "kb": "kb/宏观"}],
  "active": [],
  "flow": "views_then_debate",
  "triage": {"enabled": true, "profile": "detective_fast",
             "batch_minutes": 5, "min_score": 6, "limit": 12},
  "audit": {"enabled": true, "capability": "audit", "action": "review", "name": "审计/风控"},
  "kb": {"enabled": true, "dirs": {"supervisor": "kb/经理"},
         "rag": {"cmd": "", "top_k": 3, "chunk_chars": 500, "max_chars": 1600}},
  "debates": "per_seat",
  "rounds": 3,
  "judge_every_round": false
}
```

| 字段 | 作用 |
|---|---|
| `analysts` | 研究员库：**一条一个人**（id/name/sector/etf/keywords/kb），加一条就多一位 Worker |
| `active` | 本次默认派谁；空 = 全部。命令行 `--analysts 宏观,AI` 优先（id 或名字都认，写错直接报错） |
| `flow` | `views_then_debate`（默认：分发→观点→经理汇总→辩论→审计→报告）或 `analyst_debate`（旧：直接开辩） |
| `triage` | 新闻评估开关与口径；`batch_minutes` 默认 5，空批跳过；`min_score` 过线才进评议 |
| `audit` | 辩论后的独立复核（通过/有条件通过/驳回）；`enabled=false` 可关 |
| `kb` | 每个角色的知识库目录与 RAG 设置（见第 9 节） |
| `debates` | `per_seat`（每位分析师一场）/ 整数 N（合成 N 场）/ `{"sessions":[...]}` |
| `rounds` / `judge_every_round` | 轮数、是否每轮裁决（默认只在最后裁一次） |

### 7.2 `config/limits.json`（硬上限，超了会被引擎拒绝）

- `debate.max_participants = 6`、`max_speeches = 24`、`max_rounds = 10`
- 4 位分析师 × 3 轮 = 12 条发言，留足复核余量；
- **8 席（4 分析师 + 4 辩手）超过 `max_participants`**：`participants()` 默认只返回分析师，辩手要 `with_debaters=True` 且**逐席调用**，不要整包提交给 `debate/run`（已修 + 回归测试；空 panel 现在会直接报错，不再静默出 0 发言报告）。

## 8. 取数契约

### 8.1 新闻

取数四级，任一可用即可；字段缺就当缺，不补 0、不编造：

| 级别 | 配法 |
|---|---|
| Hub 检索能力 | `run_once --search-mcp "<mcp 命令>"` |
| 取数命令 | `NEWS_FETCH_CMD="python my_news.py"` 或 `--news-cmd` |
| 新闻池文件 | `NEWS_FEED_FILE=/path/news.json` |
| 直接粘贴 | `--news "标题/正文…"` 或 `--news-file` |

命令 stdout（数组或 `{"items":[...]}`）：`title`、`summary|text|content`、`source`、
`published|published_at|publish_time|datetime`、`url`。

要点：正文命中也会被分发与评估（不只标题）；`published_at` 与 `published` 都认，
否则新闻会全落“未标时间”。

### 8.2 行情（由你自己算，不由新闻抓）

```json
{"as_of": "2026-11-27",
 "spot": {"上证指数": {"close": 3606.49, "chg_pct": 0.62, "amount_yi": 5120.3}},
 "history": {"上证指数": {"ma40": 3500.0, "dev_ma40_pct": 3.04, "above_ma40": true,
                          "ret5": 0.8, "ret20": 1.9, "low20": 3400.0}},
 "missing": {}, "source": "user"}
```

- `trade_agent --market-json/--market-cmd`：**裸 market 对象**，不要再包一层 `{"market": ...}`
- `run_once --market-cmd`：stdout 回 `{"market": {...}}` 或裸对象都兼容
- 拿不到就写进 `missing`，单个指数缺不中断整局

### 8.3 日历 / 事件官

- 自己的日历：`--calendar <json>` 或 `--calendar-cmd "<命令>"` → `[{"date","event","note"}]`
- 规则推断：`--events --horizon 7`（0 token，就地跑 `EventOfficer`）
- 推断出来的条目带 `inferred` + `basis` + `verify`，报告与送审件都保留这三项：
  **规则推出的日期要能核验，不能当既定事实**

## 9. 角色知识库与 RAG 接法

每个角色一个目录，配置在 `kb.dirs`；仓库只负责“按角色检索 + 塞进该角色提示词”，
分块/向量化/入库由外部程序负责。

| 角色 | 目录 |
|---|---|
| 电子 / 医药 / 宏观 / AI | `kb/电子`、`kb/医药`、`kb/宏观`、`kb/AI` |
| 经理（Supervisor） | `kb/经理` |
| Debate·质询方 | `kb/质询方` |
| 审计/风控 | `kb/审计` |
| 新闻研究员 | `kb/新闻` |

- 支持 `.md` / `.markdown` / `.txt`（UTF-8），按空行分段；加文件即生效，目录不存在就跳过
- 分析师条目里的 `kb` 优先于 `kb.dirs`；`kb.enabled=false` 全员关闭
- 检索词 = 议题 + Coordinator 分给该角色的事件 + 席位关注点
- 本地兜底：切块 → 关键词/两字切片打分 → 前 `top_k` 块，总量 ≤ `max_chars`；
  小目录（≤5 块）无命中时取前 2 块，避免“配了从不生效”

**换成真正的 RAG**：`kb.rag.cmd = "python /path/to/rag_query.py"`（或环境变量 `KB_RAG_CMD`）。

stdin：

```json
{"role": "analyst_macro", "dir": "/abs/path/kb/宏观",
 "query": "国常会 降准 …", "top_k": 3, "max_chars": 1600}
```

stdout：

```json
{"chunks": [{"text": "……", "source": "政策传导笔记.md#2", "score": 0.83}]}
```

- 非 0 退出码 / 输出非法 JSON / 超时 25s → 自动退回本地检索，知识库块标“外部 RAG 不可用”，辩论不中断
- 仓库不假设任何向量库；入库、增量更新、权限都在你那个程序里

### 9.1 角色切换与记忆边界（同一个 Agent 绑多个角色）

省进程时，一个 Agent 可以绑多个角色（`limits.roles.co_locate`）。这不会把知识库串掉，原因三条：

1. 角色→目录的绑定在**注册时**完成：每个席位一个 handler，席位字典（含 `kb`）用默认参数绑定，
   不靠运行时猜“现在是谁”；
2. 每次调用重新解析：`_kb_retrieve(person, params)` 只认本次 capability 的目录，顺序切换、
   并发切换都一样（实测 12 个并发调用，宏观只拿 `kb/宏观`、AI 只拿 `kb/AI`）；
3. **没有跨调用记忆**：模型层是“system + 本次 prompt”一问一答，AgentRuntime 也不缓存会话，
   所以不存在“上一个角色的记忆带进下一个角色”。辩论里的 `transcript` 是任务参数，
   按 task 传、按 task 丢，不是 Agent 记忆。

要加“每个角色自己的记忆”，键必须是 `(agent_id, capability)`，不能按 agent 一把钥匙——
否则同一个 Agent 换角色就会读到别人的记忆。

### 9.2 知识库访问锁与目录边界

`examples/detective_panel/kb_guard.py` 给知识库加了三道保护：

| 保护 | 做法 | 防什么 |
|---|---|---|
| 角色锁 | 每个 capability 一把 `RLock` | 同一角色并发检索交错读；不同角色不互相阻塞 |
| 目录边界 | 先 `resolve()` 再判是否在允许根内（默认仓库根，`KB_ROOTS` 可加） | `../` 越界、指向根外的符号链接、误配到别人的目录 |
| 读锁 | 读文件加 `fcntl.LOCK_SH` | 外部程序正在写时读到半截内容 |

- 被拒绝时不静默：提示词里写“你的知识库：未注入（原因）；不要假装读过它”
- 确需把知识库放在仓库外：`KB_ROOTS=/data/kb:/srv/kb`（`os.pathsep` 分隔）
- 失败只影响该角色这一轮的注入，不中断辩论

### 9.3 前缀缓存（服务端做，本仓库只负责“排成能命中的形状”）

前缀缓存**不需要客户端接口**：DeepSeek/OpenAI 是服务端自动前缀缓存，只要两次请求的开头字节一致，
第二次按缓存价计费（DeepSeek 命中价约为未命中的 1/10，按官网当期价目）。Anthropic 需要显式
`cache_control` 标记，属于另一条路。

本仓库做的三件事（都在 `project.py`）：

1. **system 全员同一段**（`PANEL_SYSTEM`），角色身份不写进 system；
2. **共享前缀前置**（`_shared_prefix`）：议题 + 证据包 + 证据说明，逐字节一致，席位/经理/审计共用；
3. **角色专属内容后置**：身份、知识库、必查项、transcript、输出格式都排在共享前缀之后。

所以同一局里 11 次调用（2 研究员 + 6 辩论 + 2 经理 + 1 审计）共享同一段约 3.4k 字的前缀；
`judge`/`audit` 提示词也走 `_shared_prefix`，不吃亏。

**怎么验证真的命中**：`llm.chat` 会把回包 `usage` 里的命中字段归一化带回来
（DeepSeek `prompt_cache_hit_tokens`、OpenAI `prompt_tokens_details.cached_tokens`），
报告里的「缓存与用量（前缀缓存）」一节直接打 输入 token / 命中 / 未命中 / 命中率。
端点不回 usage，就如实写“无法核对”，不猜。

注意：
- 前缀有**最短长度**（DeepSeek 约 64 tokens 起）与**分钟级过期**，连续跑的辩论能命中，
  5 分钟一批的新闻评估大概率命中不了（那块应换判别模型）；
- 别把时间戳、随机 ID、`as_of` 到秒放前缀里，一放进去前缀就变了；
- 改 `_shared_prefix` 要连带改 `_judge_prompt`/`_audit_prompt`，三处前缀必须一致。

## 10. 产物与出图

- `trade_agent.py` 产出 `trade_report.md`（Markdown）、`flow.jpg`（消息流程图）、`flow_trace.json`（机器可读）
- 报告章节顺序即真实链路：议题 → 证据日历 → 事件摘要 → 新闻评估 → 事件分发 → 角色知识库 → 研究员观点 → 经理×Debate → 审计 → 裁决
- 出图需要 Pillow 与中文字体；无字体时图会退化成方框，部署时先 `fc-list :lang=zh` 确认

## 11. 密钥与脱敏

- Key 只放 `config/llm.local.json`（gitignore）或环境变量；**任何真实密钥不许进 git**
- 上传前自查：

```bash
python scripts/scan_secrets.py --staged     # 只扫暂存区
python scripts/scan_secrets.py --all        # 工作区（会跳过 gitignore 的本地 Key 文件）
python scripts/scan_secrets.py --history    # 历史提交
```

- pre-commit 钩子与三类合法位置见 `docs/SECRETS.md`；扫描只认形状明确的 Key，输出掩码

## 12. 排错速查

| 现象 | 原因 / 处理 |
|---|---|
| 报告 0 条发言却写“模型实跑” | 旧版 8 席越过 `max_participants=6`；现已改为默认只派分析师并检查 `panel.ok`，报错不吞 |
| 发言全是“【模拟·未配模型】” | `LLM_URL/LLM_MODEL/LLM_TOKEN` 三项没齐，或 `config/llm.json` 剖面为空 |
| 新闻全部“未标时间” | 源用 `published_at`，旧版只认 `published`；现已兼容四种字段名 |
| 新闻抓不到但关键词没错 | 预定日程（MSCI 调仓、月末再平衡）不在新闻流里 → 用日历/事件官，不要硬爬 |
| `degraded=True` | 取数源全不可用；报告会写明缺什么，不要当成“没有新闻” |
| 调用超时 | `config/limits.json` 的 `llm.timeout_s` / `debate.max_total_chars`，以及模型端点本身 |
| 端口占用 | `8787` 被占 → 换 `--hub` 端口，panel 与调用方要一致 |
| 图里中文是方框 | 缺中文字体，装 Noto Sans CJK 或指定字体路径 |

## 13. 部署验收清单

- [ ] `python -m pytest -q` 全绿
- [ ] `python -m multi_agent.cli llm-status` 或 panel 自检显示目标档位“就绪、来源=env/config”
- [ ] `run_once --topic ...` 能出报告，且报告头“模拟：否”
- [ ] `trade_agent --market-json ...` 行情 as_of 与指数数对得上，`missing` 为空或有明确说明
- [ ] 新闻条数、`triage` 扫描/重要/丢弃三个数字能对上
- [ ] 分发命中数与研究员人数一致（多人命中 = 群发，未命中直给经理）
- [ ] 审计环节有输出（通过/有条件通过/驳回），且报告里在裁决之前
- [ ] `scan_secrets.py --all` 无命中
- [ ] 产物目录只包含报告与图，无临时密钥/日志
## 9.4 角色绑定技能（不是 Agent 绑定）

**绑定键是角色**（`capability`，如 `risk_manager`、`bond_macro`），不是 Agent 实例。
一个 Agent 可以轮着扮多个角色，每个角色读自己的技能与知识库，互不串——和 9.1 的记忆边界同一条线。

```json
"seats": {
  "risk_manager": {
    "kb": "kb/债券风控",
    "skills": [{
      "name": "债券分析",
      "path": "../../skills/user/债券分析/SKILL.md",
      "sections": ["预测与 Slope 入口", "利差预测怎么做"],
      "max_chars": 1800
    }]
  }
}
```

**技能之间互相独立**：各自按自己的 `max_chars` 截断、不共享预算；各自 try/except，一个读不到只写它自己那句「未注入（原因）；不要假装读过它」；各自成一个 `【技能：名】` 块。

三条注意：

1. **只摘小节**，别整份塞。技能文件开头是「用户问 X 时使用」——那是写给调用者的，席位读了只会被带偏；而且这类祈使句进提示词等于给了一份新指令。
2. **只能按 `## ` 标题摘**。节内的加粗小标题（`**利差口径表**`）抓不到，此时会明确写「没找到指定小节，未注入」，不会静默成空。
3. **路径白名单**：仓库根 + `SKILL_ROOTS` + 同级 `skills/`；`..` 与符号链接先 `resolve()`，越界拒绝。技能在仓库外时要确认落在白名单内。

## 9.5 三档模型：fast / think / debate

| 档位 | profile | 谁在用 | 选型标准 |
|---|---|---|---|
| fast（判别） | `detective_fast` | 新闻 triage 打分、关键词复核 | 判别/归并，不需要推理；免费小模型够用 |
| think（思考） | `detective_deep` | 行业分析师、经理汇总 | 要判断与论证，必须能推理 |
| debate（辩论） | `debate` | 正方/反方辩手、质询方 | 单独一档：想换更便宜或更强的模型时只改这里，不动判断席 |
| judge（裁决） | `judge_pro` | 风控闸门、审计、终审 | 错一次代价大，不降档 |

三条约定：

1. **辩论别塞进 think**：辩手和判断席共用档位时，没法单独给辩论降本或升级（用户 2026-11-29 明确要求拆开）。
2. **fast 只做判别**：小模型做判断会答不准，重跑一次抵掉省下的钱。
3. **改档位只改 `config/llm.json`**，代码里只写档位名（`profile`），不写模型名。

自检：

```bash
python -c "from multi_agent.integrations.llm import status; print(status()['profiles'].keys())"
# 或
bash examples/detective_panel/start_panel.sh   # 启动前会逐档打印「就绪/未配置」
```
