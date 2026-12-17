# as_of 注入与产物 schema 层

两份机制，解决两个"看不见的错误"：回测看见未来、模型输出不合契约之后行为不可预期。

## 一、as_of：截止日收成一处

### 问题
取数函数各自调 `datetime.now()`，`as_of` 只写在信封 meta 里。于是 2026-11-27 的复盘会取到
今天的行情，结论全废，而且从结果上看不出任何异常；同一份 `as_of` 在不同接口含义也不同
（`equity_fundamental` 认、`equity_technical` 被 `**_` 吞掉）。

### 机制
`multi_agent/frameworks/asof.py`

| 函数 | 作用 |
|---|---|
| `normalize(v)` | 宽松归一：`2026-11-27` / `20261127` / `2026/11/27` / `datetime` → `YYYY-MM-DD`；形似日期（`2026-02-30`）返回 `None` |
| `parse(v)` | 严格解析，认不出抛 `ValueError`（建 run 时用） |
| `clamp(v, ceiling)` | 钳在 `ceiling`（默认今天）之内 |
| `bind(params, require=)` | 取并校验运行参数里的 `as_of`；缺且 `require` → 抛；晚于今天 → 按今天钳制并返回 finding |

### 编排侧约定
- 流水线写 `"as_of": "required"` → 建 run 时缺截止日**直接拒绝**（与 `foreach` / `guard` 配错同样"建 run 前就拒绝"）。
- 步骤写 `"as_of": True` → 协调者把 run 级截止日注入该步 `params["as_of"]`；步骤自己显式给了不覆盖。
  **只有声明的步骤才注入**：全量塞会把不认这个键的 handler 变成非法关键字参数。
- 参数模板可用 `${as_of}`（来自 run 上下文顶层）。
- run 快照带 `as_of`；晚于今天被钳制时在 `warnings` 留痕（`step: "as_of"`）。

### 取数侧约定
- `market_data.equity_technical(code, asof=...)`：只用到截止日为止的 bar（此前该参数被 `**_` 吞掉）。
- `equity_fundamental` 原有 `asof` 语义不变。
- 应用侧 `debate_stock/scripts/macro_collect.py`：`collect(as_of)` 设模块级 `_AS_OF`，取数统一走 `_end_date()`。
- `micro_collect.py`：`stock_spot` / `sector_flow` **只有最新快照、无按日回溯**，因此 `as_of` 不是今天时
  落一条 gap（"历史复盘时不能当 as_of 当日值"），不假装拿到了历史数据。

### 边界
`equity.flow` / `equity.risk` / `industry.*` 仍读库内最新一版，未做截止日过滤；
需要按日回溯时应先补采集侧的历史落库，而不是在这里编一个数。

## 二、产物 schema 层

### 问题
同一句坏 JSON 在四个入口四种后果：`plan_accept` 手写 dict 检查、`adversary` 退规则判定、
`audit` 记 warn、`hub_entry` 裁决硬拒。调用方无法预期"这次降级了没有"。

### 机制
`multi_agent/frameworks/schemas.py`

```python
out = schemas.accept(data, schema, on_invalid="degrade")
# {"ok": True, "level": "degraded", "findings": [{"path","message"}], "data": {...}, "reason": "..."}
```

| `on_invalid` | 不通过之后 |
|---|---|
| `strict` | `ok=False`、`level="failed"`、`data=None` |
| `degrade` | 先剔掉不合规的**非必填**字段（`prune`），再看主干；主干仍不合规 → `failed`，否则 `level="degraded"` |
| `lenient` | 只记录 findings，数据原样放行 |

- `parse_json(text)`：容忍 ```json 围栏与前后废话，按**括号配平**截取（旧的 `\{.*\}` 正则会被串内的 `}` 提前截断）。
- `parse_accept(text, schema, ...)`：抠 JSON → 校验 → 降级；解析失败单独成 `level="unparsable"`，**不假装通过**。
- `validator=` 注入：需要 `$ref` 的契约（应用侧 `contracts/*.schema.json`）由调用方提供校验函数，
  降级语义与返回结构共用这一份。

### 接线
- `integrations/adversary.py`、`integrations/audit.py`：JSON 抠取统一走 `schemas.parse_json`（行为不变）。
- `debate_stock/hub_entry.py` 的 `decision/validate`：契约仍由本仓 `contracts.check`（支持 `$ref`）判，
  但结果结构走 `accept(..., on_invalid="strict")`，返回里新增 `level` / `findings`，硬拒语义不变。

## 测试
- `tests/test_asof.py`：解析/钳制/`required` 拒绝/步骤注入/`${as_of}`/未声明不注入/未来钳制留痕。
- `tests/test_schemas.py`：三档策略、`prune` 语义（必填类型错不放行）、围栏与括号配平、`unparsable`、validator 注入。
- 应用侧 `debate_stock/tests`：181 passed（含 `test_decision_contract.py`、`test_hub_entry.py`）。