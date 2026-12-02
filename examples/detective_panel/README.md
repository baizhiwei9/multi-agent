# 正反辩论（detective_panel）

框架内检索 → 分析师（人数由 `config/detective_panel.json` 的 `analysts` 决定）各与一场 Debate 对话
→ 讨论完交给 Supervisor（经理）汇总 → 出报告。

```
关键词 ─→ news/collect（框架内检索：调 Hub 的 search/*，过滤去重）
             ↓
正方·政策与基本面 ┐
正方·资金与技术   ├─ 同读一份证据 → 逐席发言（每轮能看到前面的人说了什么）
反方·估值与盈利   │        ↓
反方·历史与情绪   ┘   裁决官（最后一轮才裁，只跑 1 次）
                        ↓
                   BULL / BEAR / NEUTRAL + 置信度 + 证伪触发
```

## 零、一句话跑一局（推荐入口）

不用记参数：给一句话，关键词自己切、新闻自己取、报告自己落盘。

```bash
python examples/detective_panel/run_topic.py "国常会后A股是否开始构筑底部"
```

- 关键词：按标点切 clause，**整段不动**（不会把「国常会」拆成「国常」+「后A股」）；
  5-6 字再加前 3 / 后 3；长句走 3-gram 滑窗，纯功能词组合（「是否开」「会后」）被剔除
- 新闻窗口：`--since "2026-11-27 00:00"` 卡死起点（**防搜到去年**），不给就按 `--hours` 从此刻倒推；
  跑完**报告头第一行就写窗口 + 命中/扫描条数**，stdout 也回显，能当场核对
- 取数：默认调 `fetch_news.py`（新浪 7x24 + 央视），窗口 `--hours` / `--pages` / `--since` 可调
- 行情：**不由新闻抓**。`--market-cmd "<你的命令>"` 让行情 agent 出（stdout 回 `{"market": {...}}`），
  或你自己算好后 `--evidence` 传（见第七节）
- 产物：`out/<YYYYMMDD-HHMM>-<句子前 20 字>.md`，一议题一份，互不覆盖
- 手工覆盖：`--keywords "国常会,逆周期"`；不取数：`--no-fetch --news "..."`

贴进 DSH 的完整话术见工作区 `DSH-一句话跑一局.md`。

## 零·A、一条命令：自动起 MCP server，多个 sub agent 自动交流

```bash
python examples/detective_panel/run_autopilot.py "国常会后A股是否开始构筑底部"
```

它自己完成：切关键词 → 取新闻 → 起 Hub + worker → 按发言顺序给每个角色起一个
`mcp-server --coordinator`（stdio 子进程）→ 各 sub agent `panel__claim` 领角色 →
每轮先 `panel__read` 拿前文再 `panel__speak` → 出报告 `out/<时间>-<议题>.md`。

- 角色池：默认取项目里「会说人话」的席位（有 brief/argue），顺序＝分析师 → 辩手 → 经理 → 质询；`--roles` 可指定
- 轮次：`--turns 2` 让每席说两轮（第二轮能看到第一轮的全部发言）
- 不取数：`--no-fetch`；直接给正文：`--news "..."`
- 无 `LLM_TOKEN` 时发言是「模拟·未配模型」，但**角色分配、发言顺序、互相可见都是真的**
- 跑完会打印一段可直接贴进 DSH 的提示词（同一流程的外部版）

关键点：**谁扮谁由协调者分配并记录**（共享 `PANEL_CLAIM_DB`），不能抢占；
发言仍由 Hub 上的 worker 执行，协调者不持 Key、不生成观点。

实跑（无 token，验证链路）：10 席自动领到 10 个角色，按顺序发言 #1–#10，
报告落盘；把 `LLM_TOKEN` 配上就是真模型在讨论。

## 零·附：日历从哪来（别指望新闻官）

实测（2026-11-28，新浪 7x24 + 央视，72 小时 520 条）：`季度评审` / `季度调整` / `调仓` / `被动资金`
**命中 0**；`MSCI`/`明晟` 只有 1 条无关的北欧指数快讯。所以「MSCI 11 月评审 11-30 收盘实施」
这种**预定日程**，给再准的关键词也采不到——它不在新闻流里，得靠日历。

| 来源 | 写法 | 说明 |
|---|---|---|
| 你自己的日历 / 交易系统 | `--calendar <json>` 或 `--calendar-cmd "<命令>"` | 最准；命令 stdout 回 `[{"date","event","note"}]` |
| **事件官（规则推）** | `--events --horizon 7`（就地跑，0 token） | 月末/季末/第几个周几这类可编码的规律，自己推出来并标 `fact`/`inferred` |
| 先检索再落盘 | `--calendar cases/calendar.example.json` | 让联网 agent 先查官方公告，写成 json 再跑（示例内置 MSCI 11 月三条） |
| 不给 | 省略 | 报告写「日历：未提供（不凭记忆补日期）」 |

为什么不让脚本自己爬 MSCI 官网：实测 `www.msci.com` 直连返回 **reCAPTCHA 挑战页**，新浪搜索页返回空壳
（640 B），公开脚本爬不到。硬爬只会拿到假数据——宁可不给，也不编日期。

### 零·附二：事件官——把「预定事件」从日期规则里推出来

新闻管**已发生**，事件官管**将发生**。`--events` 就地跑 `EventOfficer`（`multi_agent/frameworks/events/`），
0 token，纯日期规则 + 文本抽日期：

```bash
# 单独看事件官推了什么
python -m multi_agent.frameworks.events.officer --today 2026-11-28 --horizon 7
# → 2026-11-30  MSCI 半年度指数审议实施（收盘后调仓）  [inferred]
#    2026-11-30  月末指数再平衡 / 被动资金调仓窗口      [inferred]

# 并进辩论证据包（报告头会写「事件官：N 条（fact x / inferred y）」）
python examples/detective_panel/run_topic.py "今天有什么预定事件会影响本周A股" \
    --events --horizon 7 --rounds 5
```

三路生成，互不掺和，每条都必须回答 `basis`（凭什么这天）和 `verify`（怎么核）：

| 路 | 来源 | kind | 备注 |
|---|---|---|---|
| `rules` | `config/events/rules.json` 里的日期规则 | `inferred` | 月末最后工作日、季末、第 n 个周几、固定日；改 json 不用改代码 |
| `facts` | 新闻原文里的「日期 + 事件词」 | `fact` | 原文写明了才算，链接进 `verify` |
| `infer` | 可选：模型基于先验想起的 | `inferred` | **没有 `verify` 直接丢弃**，宁可少一条 |

分工不变：事件官只出**候选 + 核验方式**，不替模型下结论；`debate` 引擎一行没改——
它照旧只排顺序、回灌、控预算、判收敛，日历从证据包进来。

月末工作日只按星期算，**不含法定节假日**；真排期请用 `--calendar-cmd` 接你自己的交易日历。

## 一、检索在框架内，调用方只递关键词

`multi_agent/frameworks/news/` 已有采集与关键词过滤（`NewsWatchFramework`、
`DataHubNewsCollector`、`RuleNewsCollector`、`StaticNewsCollector`），但它只做
**过滤/分流**，取数必须注入 `fetch`。本项目的 `news/collect` 按四级取数：

| 优先级 | 来源 | 怎么配 |
|---|---|---|
| 1 | Hub 上的 `search/<action>` 能力 | `--search-mcp "<搜索 MCP 启动命令>"`（内部用 `MCPAgent` 挂载），或独立跑 `multi-agent mcp-agent --hub ... --command "<cmd>" --prefix search` |
| 2 | **取数命令** | `--news-cmd "<命令>"` 或环境变量 `NEWS_FETCH_CMD`；命令 stdout 输出 JSON（数组或 `{"items":[...]}`），字段 `title` + `summary`/`text` + `source` + `published`/`published_at` + `url` |
| 3 | 新闻池文件 | `NEWS_FEED_FILE=/path/news.json`（离线/回放） |
| 4 | 调用方粘贴正文 | `--news "要点……"`（不检索的退路） |

第 2 级是为私有数据源准备的：**取数逻辑留在你的私有仓，公开仓只认“命令 + JSON”**，
不用把私有库名或依赖写进来。

四级都拿不到时，`news/collect` 返回 `degraded` + 具体原因（例如
“没有可执行 search/search 的存活 Agent”“未配置取数命令”），**不会编造新闻**。

关键词格式：逗号、顿号、分号、空格都当分隔符。命中规则是标题或摘要包含任一关键词；
同标题只留一条。

> **DataHub 不是默认依赖**：本 panel 默认走 `fetch_news.py` / `EventScout` 的公开源，
> 不 import `data_hub`。要接 DataHub，按 `docs/NEWS_COLLECTION.md` 写一个
> `NewsCollector` 子类（或注入 `NEWS_FETCH_CMD`），核心框架只保留契约与说明。

## 二、默认参数（就是要省 token）

| 项 | 默认 | 为什么 |
|---|---|---|
| 席位 | 4（2 正 + 2 反） | 再多就是互相说服，且每轮成本线性叠加 |
| 轮次 | **3** | `debate.max_rounds` 上限 10；3 轮足够暴露分歧 |
| 裁决 | 只在最后一轮裁 1 次 | `judge_every_round=False`，省掉中间 2 次调用 |
| 调用总数 | **4×3 + 1 = 13 次** | `max_speeches=24`，留了 11 条余量 |

> 成本结构：调用次数 13，但**输入随轮数累积**（每轮每个席位重读此前全部发言），
> 总 token 接近平方增长，不是 13 × 单条。

## 三、模型档位（fast / think / debate 三个不同模型）

| profile | 默认模型 | 谁在用 | 为什么是这个 |
|---|---|---|---|
| `detective_fast` | `THUDM/GLM-4-9B-0414` | 新闻 triage 打分、关键词复核 | 判别/归并，不需要推理；硅基流动免费档 |
| `detective_deep` | `deepseek-ai/DeepSeek-V4.1-Flash` | 行业分析师、经理（Supervisor） | 要判断与论证，必须能推理 |
| `debate` | `deepseek-reasoner`（DeepSeek 官方，Pro 档） | 正方/反方辩手、Debate 质询方 | 单独一档、单独一个模型；这一档跨到官方端点，闲时输入 4.5 vs 12、输出 13.5 vs 24（各约 1/2.7、1/1.8） |
| `judge_pro` | `deepseek-ai/DeepSeek-V4.1-Flash` | 风控/审计裁决、终审 | 裁决要稳，Flash 够用且便宜 |

模型映射放 `config/llm.json`（可提交），**Key 只放环境变量或 `config/llm.local.json`**（已 gitignore）。
**端点默认不写进仓库**（`url` 留空，由 `LLM_URL` 给），否则「未配置模型」这条降级路径就测不出来了；
唯一例外是 `debate`：这一档要跨到 DeepSeek 官方端点，`url` 因此写死在配置里，是有意的跨端点档。

```json
// config/llm.json
{"profiles": {
  "detective_fast": {"model": "THUDM/GLM-4-9B-0414"},
  "detective_deep": {"model": "deepseek-ai/DeepSeek-V4.1-Flash"},
  "debate":         {"url": "https://api.deepseek.com/v1",
                     "model": "deepseek-reasoner",
                     "token": "${ENV:DEEPSEEK_TOKEN}"},
  "judge_pro":      {"model": "deepseek-ai/DeepSeek-V4.1-Flash"}
}}
```

```bash
export LLM_URL=https://api.siliconflow.cn/v1   # 其余档：硅基
export LLM_TOKEN=sk-...                        # 硅基 Key
export DEEPSEEK_TOKEN=sk-...                   # 官方 Key（只有辩论档用）
```

> 混用端点时，成本表逐行按该行模型实际所在的端点选价（两家各按自家单价），图脚注会标「混用端点」。
> 不配 `DEEPSEEK_TOKEN` 时，`debate` 档直接按 `degraded` 降级（这一档不记账）：配置里显式写了
> `${ENV:DEEPSEEK_TOKEN}`，就**不会回退** `LLM_TOKEN`——拿硅基 Key 去打官方端点只会 401，
> 还会把别家 Key 发过去。官方高峰（工作日 9-12 / 14-18）输出 27 元/百万 token，比硅基的 24
> 还贵，长辩论尽量避开这段。

> 三档是**三个模型**，不是「三档共用两个模型」。辩论换模型只改 `debate` 这一档，
> 不动判断席；嫌 Pro 贵，把它改回 Flash 即可。

档位可由调用方覆盖：`context.models = {"bear_memory": "judge_pro"}`，按 capability 精确匹配，
写错名字就退回默认。

## 四、一条命令（手机端 / 没有终端）

不用起服务、不用配 MCP，DSH 执行一条就完事：

```bash
cd ~/multi-agent && LLM_TOKEN=sk-你的key \
python examples/detective_panel/run_once.py \
  --topic "国常会后A股是否开始构筑底部" \
  --keywords "国常会,逆周期,构筑底部" \
  --search-mcp "<你的搜索 MCP 启动命令>"
```

`--search-mcp` 是可选的：给了就把这个 MCP 挂成 `search` 能力，检索官按关键词去调；
不给就用 `--news-cmd`（见下），再没有就退到 `NEWS_FEED_FILE`，最后才是 `--news` 粘正文。

### 素材从哪来（宏观 + 股票 + 新浪）

`fetch_news.py` 把三类公开源打包好，不需要任何 Key：

| 源 | 接口 | 给什么 |
|---|---|---|
| 新浪财经 7x24 | `zhibo.sina.com.cn` 公开接口 | 宏观 + 市场快讯（主力源，可翻页） |
| 央视新闻联播 | akshare `news_cctv` | 政策口径最硬的宏观通稿 |
| 商品/私有源 | `--extra-cmd "<你的命令>"` | 你自己仓里的源；公开仓只认命令 + JSON |

```bash
python examples/detective_panel/fetch_news.py --hours 30 --pages 3
```

输出 `{"items": [...], "meta": {...}}`：**只有新闻，不含任何行情**。要行情就自己算好后
用 `--evidence` 传（见第七节）——新闻里没有、也不该有行情，两者不掺和。

实测（2026-11-28 01:21）：新浪 199 条 + 央视 25 条 → 去重后 120 条；
关键词「国常会/逆周期/政策/央行/降准」扫 120 条命中 4 条。

> 取数端只花网络时间，不占 DeepSeek token；进模型的只有命中后拼出的 digest。

## 五、成本量级

DeepSeek Flash（2026-09-10 12:00 起空闲时段：输入 1 元/百万、输出 4 元/百万；
工作日 9-12、14-18 高峰翻倍；周末全天低谷）：

| 项 | 一局用量（实测） | 空闲时段 | 高峰时段 |
|---|---|---|---|
| 输入 | ≈27.6k tokens（含新闻摘要，13 次累计；不含行情） | ≈0.028 元 | ≈0.055 元 |
| 输出 | ≈1k tokens（真实模型） | ≈0.004 元 | ≈0.008 元 |
| **合计** | | **≈0.032 元** | **≈0.063 元** |

一局 **三分到六分钱**，一天跑十局约三毛到六毛。取数（新浪/央视）不占 DeepSeek token。
价格会变，跑前按官方价格页核对；上表是估算（按字符×0.75 折算），不是账单。

## 六、还有别的用法

```bash
python examples/detective_panel/run_demo.py      # 零依赖跑通链路（不检索）
LLM_TOKEN=sk-xxx bash examples/detective_panel/start_panel.sh   # 常驻 Hub，给 DSH 走 MCP 调
```

`start_panel.sh` 会打印贴进 DSH 的 MCP 配置；同机走 `127.0.0.1`，不需要公网 IP。

## 七、证据包（行情你自己算）

行情不是新闻能替代的，也**不该由取数脚本顺手抓**：点位、MA40、成交额、两融、PCR 等
由你自己算好后，按 `cases/guochanghui.demo.json` 的结构写成 JSON，用 `--evidence` 传：

```bash
python examples/detective_panel/run_once.py --topic "..." --keywords "..." \
  --evidence /path/evidence.json
```

`market` 字段会压成「一个指数一行」（点位、涨跌幅、成交额、MA40 上下方、近 5/20 日）——
证据包每次发言都要重读，13 次调用，字段越少越省 token。模板里这些字段全为 `null`
占位；空着时报告结论只代表「基于新闻的判断，不含技术面」。

## 八、文件

| 文件 | 作用 |
|---|---|
| `project.py` | 辩手 4 席（可选）+ 分析师（按配置生成）+ 检索官 + Supervisor + 报告官 |
| `run_once.py` | 一条命令跑完（检索 → 辩论 → 报告 → 成本） |
| `run_demo.py` | 零依赖端到端演示（内存 Hub，不检索） |
| `serve_panel.py` | 常驻服务：Hub + N worker，打印 DSH 的 MCP 配置 |
| `start_panel.sh` | 一键启动 + 端点自检 |
| `cases/guochanghui.demo.json` | 证据包模板（全占位） |

## 九、边界

- 只做讨论与裁决，不构成投资建议；证据空着时的结论一律不作数。
- 位置在 `multi-agent` 公开仓，**不得引用私有库**。
- 席位/轮次/字数/token 上限在 `config/limits.json` 的 `debate` 段，改配置不改代码。
- **用哪个研究员**：`--analysts 宏观,AI`（或配置 `active: ["analyst_macro"]`），不写就是全部。
- **新闻先评估再进评议**：`news__triage` 给每条打交易重要性分（0–10），只留过线的（默认 ≥6、最多 12 条），
  报告里有“新闻评估”一节；模型不可用时按上游分值兜底并标 degraded。
- **几场 debate、几个分析师** 在 `config/detective_panel.json`：
  `analysts` 一条一个人（加一条就多一个 Worker，ETF 也在这填）；`debates` 取
  `per_seat`（每位分析师一场）/ 整数 N（分 N 场）/ `sessions` 显式清单；`rounds` 轮数。
  改这个文件即可，不用动 `project.py` / `trade_agent.py`。