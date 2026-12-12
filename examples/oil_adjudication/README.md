# 油价裁决示例（可跑）

把「昨天油价为什么跌」做成可复现的裁决：结论拆成可证伪的原因 → 每条独立验证 →
按权重汇总，给出排序与残差。

## 跑

```bash
python examples/oil_adjudication/run.py            # 样例快照（默认，合成数据，可复现）
python examples/oil_adjudication/run.py --live     # 取真实数据；取不到即 UNJUDGEABLE
python examples/oil_adjudication/run.py --pipeline # 打印可交给 Hub 的 pipeline spec
```

产物：`out/verdict.json`、`out/report.md`（含每条来源的 asof 与 sha256）。

## 为什么默认是快照

沙箱里行情源常被挡（stooq 有 JS 挑战），EIA 需要 `EIA_API_KEY`。示例宁可**明确缺数**
也不编一个默认值——缺数据在裁决里就是 `UNJUDGEABLE`，这是这套机制的核心纪律，不是缺陷。

接真实数据：设 `EIA_API_KEY` 后跑 `--live`；行情/期权源按你的库替换 `data.py` 里的
`load_live()`，保持"取不到就进 missing"的写法即可。

## 改口径

- 原因与阈值在 `causes.py`：每条必须有 `expect`（成立时该看到什么）与 `refute`
  （什么观测能推翻它），并写 `reproducibility`（source / window / entry）。
- 权重决定排序与汇总结论；反证 ≥30% 即判存疑，≥50% 判推翻，支持 ≥60% 且反证 <30%
  才算支持。

## 注意

`fixtures/` 里是**合成数据**，仅用于演示链路与可复现性，不代表任何真实行情或 EIA 发布值。
真正的结论要用 `--live` 接你的数据源跑出来。