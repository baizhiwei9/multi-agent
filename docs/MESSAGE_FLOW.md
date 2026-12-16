# 消息传递图（flow.jpg）约定

> 每次调用 Trade Agent 跑框架，自动生成：
> `flow.jpg`（角色消息序列图）+ `flow_trace.json`（消息清单）+ `trade_report.md`（报告）。

> **骨架以 `spec/flow.json` 为准**（角色 / 边 / 阶段 / 循环 / 硬顺序，flow-spec/1.0）。
> 本文只解释“图怎么读、怎么生成”，不再单独定义角色与顺序；改动骨架请改 JSON，
> 并用 `python -m multi_agent.observability.flow_spec --trace flow_trace.json` 校验漂移。

## 1. 怎么生成

```bash
python trade_agent.py --date 2026-11-27 \
  --keywords "国常会,资本市场,A股,MSCI,PMI,美联储,韩国央行,统计局,四大行,工业企业利润" \
  --rounds 3 --out-dir trade_out
```

回放/补画（不重跑辩论）：

```bash
python -m multi_agent.observability.flow --run-dir trade_out --out flow.jpg
```

实现：`multi_agent/observability/flow.py`（序列图）+ `roles_map.py`（角色职责图）。
画图需要 Pillow：`pip install -e ".[flow]"`（或 `pip install pillow`）。

## 2. 角色（2026-11-28 已改名对齐）

| 角色 | capability | 本 panel | 职责 |
|---|---|---|---|
| **Coordinator** | `coordinator`（由 Trade Agent 承担） | 已启用 | 接活、拆步骤、往下派；不干活 |
| **Developer / Worker** | EventScout / News（取数+重要性评估）/ 分析师（人数见 `config/detective_panel.json`；`--with-debaters` 再加 4 辩手）/ 行情 | 已启用 | 干活：事件、筛新闻、评议、行情 |
| **Supervisor（经理/终审）** | `supervisor` / `verdict` | 已启用 | 每轮复核 + 最后签发；**不是** pack |
| **Handoff（送审/台账）** | `handoff` / `pack, ledger` | 已启用 | 把事件+行情压成送审件、记台账 |
| Debate | `debate` / `run` | 已启用 | 默认 4 位分析师（人数见配置）；`--with-debaters` 再加 4 位辩手 |
| Judge/裁决 | 已并入 Supervisor | — | 旧名字 `judge` 已改成 `supervisor` |
| 风控官 / 审计 A / 审计 B(J) | `risk` / `auditor` / `J` | **未启用** | 在 `futures_balance`；见子图 B |

- 改名对照：`judge` → `supervisor`；`supervisor`（pack/ledger）→ `handoff`。
- MCP 工具：`supervisor__verdict`、`handoff__pack`、`handoff__ledger`。

## 2.4 新闻评估（triage）：先把噪音挡在外面

抓完新闻不直接进评议：`news__triage` 先给每条打 0–10 的**交易重要性**分，写一句“影响哪个变量”，
只把 `>= min_score`（默认 6）的送进证据包，最多留 12 条；模型不可用时按上游分值兜底并标 `degraded`，
不假装评估过。报告里有“新闻评估（重要性过滤）”一节，图里有 `News(新闻评估)` 泳道。

## 2.5 配置（改 JSON，不改代码）

`config/detective_panel.json`：

- `analysts`：**研究员库 = 这个列表**（电子/医药/宏观/AI），每条给 `id` / `name` / `sector` / `etf`；
  加一条就多一个 Worker（自动注册 `analyst_*__brief`，行业证据按 `etf` 去抓）。
- `active`：本次默认派谁（空=全部）；也可命令行 `--analysts 宏观,AI` 临时选，
  写 id 或名字都认，写错直接报错（不静默换人）。
- `debates`：`per_seat`（每位分析师一场 debate）｜整数 N（分 N 场，席位轮流分组）｜
  `sessions` 显式清单 `[{"name": "...", "seats": ["capability", ...]}]`。
- `rounds`：每场轮数；`judge_every_round`：true 时每场每轮让 Supervisor 复核（默认只在最后汇总一次）。
- 优先级：命令行 `--config` > 环境变量 `PANEL_CONFIG` > 上面这个文件。

## 3. 轮数、汇报与出报告的先后

**讨论 → 经理汇总 → 报告**，这三步是硬顺序：`trade_agent` 跑完所有 debate 场次后，
必须调一次 `supervisor__verdict`（把各场 transcript 合并成一份汇总稿）拿到经理裁决，
才允许进 `report/build`；图里第 40–42 条消息就是“提交经理汇总 → 汇总（经理）→ 经理汇总裁决”。



- **默认 3 轮**（`trade_agent.py` 与 `panel_params` 都是 3；`limits.debate.max_rounds=10` 只是上限）。
- **默认席位只有分析师**（电子/医药）：每个人只跟 Debate 对话，不带正/反方帽子；要正反对辩加 `--with-debaters`。
- **每个席位每轮 1 次**：默认 4 位分析师 × 3 轮 = **12 条发言**（带辩手时逐席调用 8 位，但不整包提交给 debate/run）；图上逐轮画出来
  （R1/R2/R3 各有“派题/发言”一对往返），不是只在一条泳道里写“共 3 次”。
- **每个角色一种颜色**：席位与 Debate 的那对往返用该席位自己的颜色（电子紫、医药青…），
  Debate 红、Supervisor 琥珀、Reporter 绿，一眼分清谁在说话。
- `judge_every_round=True`：每轮全部席位发言后，Supervisor 复核一次；3 轮 = **3 次复核**。
- 前 2 次复核（R1、R2）通过 `supervisor_feedback` 回灌给下一轮；所以 3 轮里 **Debate 至少收到 2 次 Supervisor 反馈**，R3 是终审。
- `judge_stop_on_converge`：Trade Agent 设为 `False`（强制跑满 3 轮）；通用 panel 默认 `True`，保留 `judge_converged` 早停。
- **消息图先交给 Reporter 再落盘**：Trade Agent 在 `report/build` 之前就把 `flow trace`（59 条消息）传给 Reporter，
  报告里有一节“消息流程图（Debate ⇄ 每个 Worker × N 轮 → Reporter）”；`flow.jpg` / `flow_trace.json` 只是同一份 trace 的图与机器可读副本。

## 4. 消息清单（2026-11-27 实跑，4 位分析师 + Supervisor × 质询方 3 轮，59 条消息）

| # | 从 → 到 | 传的是什么 |
|---|---|---|
| 1–7 | TA → Hub → EventScout → 数据源 | `events/scan` 派发、6 源爬取、EventOfficer 补日历、结果回传 |
| 8–9 | TA ⇄ Handoff | `pack(events_digest + 行情)` → 送审件 |
| 10–11 | TA → Hub → Debate | `debate/run {Supervisor × 质询方, 3 轮}` |
| 12–53 | **Debate ⇄ 4 位分析师 + Supervisor × 质询方 3 轮** | 每轮逐席：`派题 R{r}`（行业问题）→ `发言 R{r}`（字数/立场）；经理汇总后与质询方逐轮辩论 |
| 54–55 | Debate → Hub → TA | 18 条发言 + 裁决 + 预算 |
| 56–59 | TA → Hub → **Reporter** → TA → 自己 | `report/build`（panel + flow trace）→ Markdown（含消息流程图）→ 落盘 `trade_report.md / flow_trace.json / flow.jpg` |

> 完整 59 行（逐条 seq / 载荷）在报告的“消息流程图”一节与 `flow_trace.json` 里；图见 `flow.jpg`。

## 5. 图怎么读

- **横轴**：TA/Coordinator → Hub → EventScout → 数据源 → Handoff → Debate → Supervisor → Reporter；
- **纵轴**：消息序号；蓝=请求，绿=返回，紫=自处理；
- **蓝框 loop**：第 12~14 条消息的循环，标注 `loop 1..3（复核×3，回灌×2）`；
- **右侧表**：每条消息的 `from→to` + 载荷摘要；`flow_trace.json` 是完整版；
- **子图 A**：Agent ↔ Hub 注册/取任务/回结果，红叉=禁止 P2P；
- **子图 B**：futures 的风控官 + 双审计（采集⇄审计A、风控→审计A、审计A→审计B→报告）。

## 6. 约束

1. 图只画实际发生的消息；未启用的角色放在子图/说明里，不假装参与；
2. 载荷只放摘要，不把完整 transcript 塞进图；
3. 中文字体：仓库不带字体；`export FLOW_FONT=/path/to/NotoSansSC-Regular.ttf`，或安装 Noto Sans CJK / 文泉驿微米黑；PR 附了渲染好的 `docs/assets/flow.jpg`。
4. 每次运行覆盖 `flow.jpg` / `flow_trace.json`；留档复制整个 `out-dir`；
5. 默认 3 轮；要改轮数用 `--rounds N`，`Supervisor` 仍每轮复核。
