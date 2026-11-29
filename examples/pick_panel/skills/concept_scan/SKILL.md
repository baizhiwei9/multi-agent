# 概念轮动选股（concept_scan · 研究员用）

## 这是什么

从概念指数出发往下打：概念池 → 概念下的行业 → 行业里的个股，最后用缠论买点做确认。
产出是「今天哪几只票在强势概念里、且有结构确认」，**不做行业轮动排名，也不判断指数方向**。

## 口径（别改）

1. **概念池**：同花顺概念按 20 日动量排序取前 N（默认 20），剔除成员数不足的概念。
2. **行业**：概念内按成分股的行业聚类，保留资金聚集（成员等权本周收益 > 0 且分子 ≥ 3）的方向。
3. **个股**：个体 20 日动量 + 缠论结构双重门槛，只留「有买点或中枢上方」的。
4. **漏斗记账**：每一层剩下多少必须写进 `note`（`漏斗 概念 20｜行业 8｜个股 33`），
   数字对不上就是跑错了，不是口径变了。
5. **标签自洽**：`买点 xxxx@` 只在类型与中枢状态一致时才写；不一致只写状态。

## 你的用法（研究员席位）

    python3 examples/pick_panel/picks_contract_probe.py --algo concept_scan --root <case/concept_scan>

stdout 是 JSON：`{"ok","seat":"concept_scan","as_of","picks":[…],"meta":{source,title,cadence,note,n}}`

## 输出契约

- `picks[]`：`code`（补 .SH/.SZ）、`name`、`score`（20 日动量 %）、`reason`（档位｜动量）、
  `evidence.industry`（概念名）、`evidence.tags`（缠论标签、买点）。
- `as_of` 取概念数据的基准日 `base_day`，**不是脚本运行日**。

## 硬规矩

1. 只报名单，不给「买多少、什么价买、什么时候卖」；买卖点归属技术面席位。
2. `as_of` 必须念出来；与同局其他席不同日要指出。
3. 漏斗数字必须原样念，不许只说「选出 N 只」。
4. 读不到就 `ok:false` 说明缺什么（没跑过 / out/picks.json 不存在），**不许凭印象补名单**。
5. 概念名不等于行业名，别把「CPO 概念」说成「通信行业」。

## 常见追问

- 「为什么只有 5 只？」→ `--top 5` 截断，名单本身可能更长，看 `meta.n`。
- 「和 TDA 60 因子那席什么关系？」→ 概念池重叠但选法不同：这边靠 20 日动量 + 缠论买点，
  那边靠 SPD 测地漂移 + 每因子 3 只强势股；两席重合才有意义，不重合是常态。

## 归口与产物

- 算法：`precious-task/case/concept_scan/concept_scan.py`（daily）。
- 落盘：`<WS>/memory/concept_reports/<date>_concept.json`；
  统一契约走 `pick_pool.write_picks_fallback("concept_scan", …)` → `<WS>/.cache/picks/concept_scan.json`。