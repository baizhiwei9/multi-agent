# 个股备选池 / 弃选池（stock_pool · 研究员用）

## 这是什么

把当日群内报告逐票计票：被看好次数过门槛的进**备选池**（long），
被看空占比高的进**弃选池**（short）。产出是「市场共识的横截面快照」，
不是自研指标选股——它衡量的是**别人怎么想**，不是价格结构。

## 口径（别改）

1. **计票源**：当日群消息（飞书）逐条解析，一条只认一次点名，重复提及累计次数。
2. **备选门槛**：单票被看好次数 ≥ `--min-bull`（默认按配置），且空方占比不过半。
3. **弃选门槛**：看空占比 `bear_ratio` 高（打分 `score = −bear_ratio×100`），方向标 `short`。
4. **结构标签**（可选）：拓扑判定池级是否配合，给出「核心/边缘/结构未验证」三种标签；
   不配合时**不删股，只降级**。
5. **两池皆空是有效结果**：必须写清「群内报告 N 条、真正点名 M 条、最高被看好 K 次」，
   区分「数据不够」与「程序故障」。

## 你的用法（研究员席位）

    python3 examples/pick_panel/picks_contract_probe.py --algo stock_pool --root <case/stock_pool>

## 输出契约

`{"ok","seat":"stock_pool","as_of","picks":[{code,name,score,reason,evidence:{direction,tags}}],"meta":{note}}`

- `evidence.direction`：`long`（备选）/ `short`（弃选）——**两个池子混在一个数组里**，
  必须按 direction 分开念，不能合成一个「推荐名单」。
- `tags`：`备选`/`弃选` + 拓扑标签。

## 硬规矩

1. 备选池与弃选池**不能合并排序**：一个是被看好的、一个是被看空的，方向相反。
2. 计票口径要说清：谁在说、说了几次、门槛多少，不能只说「选出 5 只」。
3. 两池皆空时说清数据量，不许说「今天没机会」——那可能是群消息没抓到。
4. `as_of` 必念；`direction=short` 的票不能出现在「可以买」的语境里。

## 常见追问

- 「为什么弃选池里有基本面很好的票？」→ 计票看的是当日讨论倾向，不是基本面。
- 「和群报告的区别？」→ 群报告是原始消息，这里是计数与门槛后的池子。

## 归口与产物

- 算法：`precious-task/case/stock_pool/stock_pool.py`（daily）。
- 落盘：`out/picks.json` + `write_picks_fallback` → `<WS>/.cache/picks/stock_pool.json`。