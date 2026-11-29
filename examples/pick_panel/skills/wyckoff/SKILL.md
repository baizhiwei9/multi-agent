# 威科夫吸筹买点（wyckoff · 研究员用）

## 这是什么

用威科夫吸筹结构（缩量下沉、枢纽中枢、VWAP 修复）识别「主力在吸」的票，
再叠缠论分型与周线标签做确认。产出是「吸筹 + 结构确认」的候选，**不是价值判断**。

## 口径（别改）

1. **吸筹识别**：价格在区间内缩量下沉、下影占比抬升、VWAP 由下向上修复三者组合命中。
2. **行业过滤**：吸筹票所属行业要有结构（行业级信号不全空），否则整条降级。
3. **个股确认**：缠论分型标签（如三买）+ 周线标签 + 是否站上 VWAP，三者作为 `tags`。
4. **打分**：`score = 100 − vw_z`（越贴近 VWAP 分越高），**同算法内可比，不跨算法比**。
5. **漏斗**：`note` 写「吸筹 N 只 → 行业过 M → 入选 K 只」，三个数都要念。

## 你的用法（研究员席位）

    python3 examples/pick_panel/picks_contract_probe.py --algo wyckoff --root <case/wyckoff>

## 输出契约

`{"ok","seat":"wyckoff","as_of","picks":[{code,name,score,reason,evidence:{industry,tags}]],"meta":{note}}`

- `reason` = 缠论分型的 `why` 原话；`tags` = 「缠论X」「周X」「VWAP上」。

## 硬规矩

1. 只报名单与结构标签，不给买卖点、不给目标价。
2. `score` 是 VWAP 距离派生分，**越靠近 VWAP 越高分**，不是「越强越高分」，别读反。
3. 「吸筹」是结构判断，不是「有主力」；不能写成资金流入结论。
4. `as_of` 用法：`wyckoff_result_at` 归一成 `YYYY-MM-DD`，不是运行时间。
5. 读不到就 `ok:false`，不许凭印象补名单。

## 常见追问

- 「吸筹 40 只为什么只剩 2 只？」→ 行业过滤 + 个股确认两层都过才留，漏斗在 `note` 里。
- 「和 SMC 买点席什么区别？」→ 那边看订单块/流动性扫荡，这边看吸筹量价结构，可互补。

## 归口与产物

- 算法：`precious-task/case/wyckoff/wyckoff_buypoint_v2.py`（daily，盘中）。
- 落盘：显式 `--json <path>`；统一契约 `write_picks_fallback("wyckoff", …)`
  → `<WS>/.cache/picks/wyckoff.json`。