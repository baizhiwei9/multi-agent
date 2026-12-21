# data_app — 采集器 + 服务端通用框架（multi-agent 下）

- **独立模式**：`python -m multi_agent.data_app serve`（或 `run` / 定时任务），不依赖页面；
- **插件模式**：DSH 侧边栏插件的 Host API 调用同一组 HTTP 接口，页面只做展示和触发。

每个数据域（股票 / 期货 / 医药竞品等）只写自己的 **采集器 + DomainSpec**，
`fetch → filter → normalize → store` 不调用 LLM；AI 只在下游的评审/盲验/对抗/
裁决/估值阶段出现，全部调用记入 `LLMCostLedger`。

## 文件

| 文件 | 作用 |
|---|---|
| `domain.py` | `DomainSpec` / `EntrySpec` / 注册表 |
| `collector.py` | `Collector` 基类、`FunctionCollector`、`CommandCollector`（包装已有脚本） |
| `ledger.py` | LLM 费用账本（模型/token/汇率/金额），按日/域/角色汇总，预算状态 |
| `runs.py` | 运行记录（queued/running/done/failed，结果 JSON） |
| `server.py` | `DataAppServer`：提交/同步跑、健康检查、日报、HTTP API |
| `cli.py` | `serve` / `run` / `domains` / `health` / `daily` / `cost` |
| `adapters.py` | 内置示例适配器：`med`（med-ci）、`debate_stock`（MATT 新闻）、`balanceai` |

## 使用

```bash
# 列出域
PYTHONPATH=. python -m multi_agent.data_app domains

# 独立模式：起服务（默认 127.0.0.1:8768）
PYTHONPATH=. python -m multi_agent.data_app serve --port 8768

# 跑一个域（--wait 同步，返回 run 记录）
PYTHONPATH=. python -m multi_agent.data_app run med --entry target \
    --params '{"target":"URAT1","indication":"高尿酸血症"}' --wait

# 日报（含“今日 AI 花费 / 预算状态 / 按角色”）
PYTHONPATH=. python -m multi_agent.data_app daily med
```

HTTP API（插件模式用）：

- `GET  /api/domains`
- `GET  /api/domains/<domain>/health`
- `POST /api/domains/<domain>/run` — body `{"entry": "...", "params": {...}, "wait": false}`
- `GET  /api/runs/<run_id>`
- `GET  /api/domains/<domain>/runs`
- `GET  /api/domains/<domain>/cost?day=YYYY-MM-DD`
- `GET  /api/domains/<domain>/daily?day=YYYY-MM-DD`

## 新增一个域

```python
from multi_agent.data_app import DomainSpec, EntrySpec, register_domain, Collector

class MyCollector(Collector):
    name = "my"
    def fetch(self, params): ...          # 确定性抓取
    def filter(self, items, params): ...  # 规则过滤（零 token）
    def normalize(self, items, params): ...  # 关键字段/枚举
    def store(self, items, params): ...   # 幂等落库（数据库锁）

register_domain(DomainSpec(
    name="my", title="我的数据", entries=(EntrySpec("main", "主视图"),),
    collector=lambda p: MyCollector().run(p),
    schedule="*/10 * * * *", daily_budget=5.0))
```

已有脚本可以用 `CommandCollector` 包装：它只消费 stdout JSON，非零退出即失败，
不会把失败包装成“空结果成功”。

## 费用与预算

- 采集器不写任何费用；AI 阶段调用 `ledger.record(domain, run_id, role, model, tokens_in, tokens_out, ...)`
  才会出现在“今日 AI 花费”里。
- `DomainSpec.daily_budget`（CNY/天）> 0 时：`budget_status()` 给出 `ok/over_by`，
  `allow_ai()` 可让 AI 阶段在超预算时自动停下；采集与落库照常。
- 日报示例：`# Demo · 今日 AI 花费（YYYY-MM-DD）`，含总金额、调用数、token、
  按角色/模型拆分、预算状态；标签 `超预算`。

## 测试

```bash
PYTHONPATH=. python -m pytest tests/test_data_app.py -q
```
