# Research Debate / Step Ledger

## 已有能力

- `plan_graph`：验计划结构、accept/refute/reproducibility；
- `integrations/debate.py`：多轮 audit / adversarial / panel 辩论；
- `research_gate`：偷懒审计；
- `research/laziness.py`：来源、proxy、证据、跳步、范围漂移；
- `research/objectives.py`：多目标、约束、Pareto。

## 新增：CompletionLedger

`multi_agent/frameworks/research/ledger.py` 把“每一步是否完成”做成状态机：

```text
pending → running → needs_evidence → needs_judge → passed
                         ↘ failed / blocked
```

每一步必须同时满足：

1. `question` 非空；
2. `acceptance` 可判定；
3. `refute` 可观测；
4. `reproducibility` 有 source/window；
5. 依赖步骤已 passed；
6. 至少一条证据；
7. 正反双方都提交论据；
8. 裁判 verdict = pass；
9. 反证条件未命中。

这解决了“模型说做完了，但无法证明每一步真的完成”的问题。

## 与辩论执行器接线

推荐两步：

1. 用现有 `debate/run`（mode=adversarial 或 panel）产出 `transcript`、双方观点和 judge verdict；
2. 把每一步的 transcript 写入 `CompletionLedger.debate()` / `judge()`，再用 `complete()` 放行。

不需要每一步都跑 LLM 辩论；可以按风险分级：

- 高风险步骤（机制判断、上线裁决）：pro + con + judge；
- 中风险步骤（指标计算）：pro + 规则裁判；
- 低风险步骤（确定性计算）：`debate_required=False`，仍必须有证据。

## 数据接口缺口

当前行业轮动数据已覆盖：

- SW L1 日线价格（31 行业）；
- 行业因子 15 个键；
- 红利/银行/国债/科创50 ETF 日线（复权）；
- DataHub 取数 provenance。

仍需补的接口：

- **PIT 财务因子**：`dividend / estimate / institution / theme / lvrg` 当前全缺失；`beta / liquidity / momentum / resvol` 有少量缺失；
- **历史行业成员与分类变更**：SW 一级行业改名、成分调整、point-in-time 归属；
- **公司行为**：拆股/并股/分红/停复牌，统一复权 provenance；
- **指数与基准权重**：用于更严格的 benchmark / 相对收益；
- **交易成本与容量**：冲击成本、换手、停牌、涨跌停、ETF 折溢价；
- **资金与事件**：北向/机构持仓、ETF 申赎、政策/新闻事件；
- **数据版本**：as-of 时间、供应商版本、失败重试证据。

这些接口应统一返回 `date / key / value / quality / source / asof`，不能让研究层自己拼口径。
