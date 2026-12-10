# 全市场风险偏好评分技能（market_risk_score）

## 这是什么

DataHub 的官方全市场风控评分：每个交易日收盘后给出一个 0~100 的分数（**越低越危险**），
派生风险档位与**全市场总仓位上限**，作为选行业、选股、择时三层的天花板。

它只回答「全市场今天允许多大仓位」。**不评个股、不给个股买卖点、不判断行业景气**——
个股结论由各自的选股/技术席负责，风控席只做闸门。

## 口径（别改）

- 三层：情绪 / 估值 / 广度；总分、档位、仓位上限、红灯都由 `data_hub.stocks.risk` 算，**不许复算或改分**。
- 缺失因子**不计分**，按可评口径归一（`weight_scale` 会 > 1 或 < 1），缺失项原样列在 `missing`；
  **缺项不等于 0 分**，也不许替它补数。
- 红灯命中（如全市场跌破 MA60 比例过高）→ 仓位上限压到 **20%**，且一票否决：原提案降级为观察。
- 分数只给档位与**上限**：高风险 20%、中性 40%、中低风险 60%、低风险 80%。
  上限不是目标仓位，更不是加仓理由。
- `as_of` 是**数据日**（最近交易日），不是运行时间；省略时由评分引擎自己回退到最近交易日。
- 文字版 `text` **逐字保留**在报告里，审计/人工核对以它为准；数字与文字不一致时停下来核对，不要挑一个用。

## 你的用法（风控席）

一条命令取齐数字与文字版（零 token，不调模型）：

```bash
python3 examples/risk_panel/risk_score_probe.py --as-of 2026-11-27
```

面板里由 `skill_exec` 起子进程，命令固定在 `config/risk_panel.json`，模型不能改：

```bash
python3 {repo}/examples/risk_panel/risk_score_probe.py --as-of {date}
```

`{date}` 是面板运行日；评分引擎会把它归一到最近交易日，并在 `as_of` 里回报真正用的数据日。
换机器/换 checkout 位置时用 `--datahub-path` 或 `DATAHUB_PATH` 指定 datahub-multi-tier；
探针也会从本仓向上找并排的 `datahub-multi-tier`。

## 输出契约

stdout 必须是 JSON：

```json
{"ok": true, "seat": "market_risk_score", "as_of": "2026-11-27",
 "score": 57.0, "grade": "高风险", "position_cap": 20, "stance": "减仓观望",
 "red_flag_hit": true, "red_flags": ["沪深300/中证500 等跌破 MA60 占比过高"],
 "missing": ["ivix", "below_book", "sw_up", "new_accounts"],
 "weight_scale": 1.1494, "text": "<文字版原文>",
 "meta": {"source": "data_hub.stocks.risk", "data_home": "..."}}
```

- `ok: false` + `reason`：取不到数或评分跑不起来。**这时按「风控未执行」处理，仓位闸门不可用**。
- `score` / `grade` / `position_cap` / `red_flag_hit` 直接来自官方接口，字段含义见 `data_hub/stocks/risk/__init__.py`。
- `text` 是文字版原文；报告里引用关键句（总分、档位、仓位上限、红灯），不要改写数字。

## 硬规矩

1. **只报该席结论**：分数、档位、总仓位上限、红灯。不越权给个股买卖点，不改写选股席名单。
2. **`as_of` 必须念出来**：每次结论都带数据日；数据日是旧的，就先说明「数据未更新」。
3. **读不到就说读不到**：`ok:false`、`missing` 非空、`weight_scale≠1` 都要明说；
   不许凭印象补分，更不许把「未执行」当成「低风险/可以满仓」。
4. **红灯优先于分数**：红灯命中时无论多少分，仓位上限 20%、一票否决，不许找理由绕过。
5. **文字版是原文**：引用时逐字，不改写、不四舍五入；数字冲突时停下来核对来源。

## 常见追问

- **「57 分是不是可以重仓？」** 不是。57 分对应高风险档位，全市场总仓位**上限 20%**；
  上限是天花板，不是建议仓位。
- **「missing 里的因子按 0 分算吗？」** 不算。缺失项不参与评分，总分按可评权重归一；
  `weight_scale` 就是分摊倍数，报告要带上它和缺失清单。
- **「分数和红灯冲突怎么办？」** 红灯优先：上限一律 20%，原提案降级观察；不因为分数「还行」就放行。
- **「周末跑出来是哪天的？」** `as_of` 是最近交易日，不是运行日；文字版标题里也会写数据日。

## 归口与产物

- 实现归口：GitHub `datahub-multi-tier` 的 `data_hub/stocks/risk/`（`market_risk_score` / `market_risk_text`
  是唯一对外入口）。改口径只改那里，面板与本技能不重算。
- 本仓只放「怎么读、怎么读得对」：`examples/risk_panel/risk_score_probe.py` + 本文件 +
  `config/risk_panel.json` 的席位绑定。
- 产物不落库：探针只回 JSON，评分明细由 DataHub 自己的日更/报告链路负责持久化。
