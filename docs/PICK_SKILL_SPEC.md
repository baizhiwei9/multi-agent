# 选股技能规范（PICK_SKILL_SPEC）

一份「选股算法 → 技能」的最小规范。满足这份规范，算法就能被面板直接调起、被合并层读、
被人按口径复核；不满足的地方只允许 **明说缺什么**，不允许补数或猜。

## 一、目录结构

```
examples/pick_panel/
  picks_contract_probe.py          # 通用探针：任何按 pick_pool 契约落盘的算法都能用
  skills/<algo>/SKILL.md           # 一个算法一份，口径 + 用法 + 硬规矩
config/pick_panel.json             # 席位注册表：seat → 技能 → exec.cmd
```

算法本体不进本仓（在两个业务仓的 `case/` 下），本仓只放「怎么读它、怎么读得对」。

## 二、算法侧：落盘契约（pick_pool）

算法只做一件事：把结果写成 `<case>/out/picks.json`（脚本还在宿主机的写
`<WS>/.cache/picks/<algo>.json`）。字段全可省，`code` 或 `name` 二选一必填：

| 字段 | 含义 |
|---|---|
| `code` / `name` | 6 位代码或名称，二者至少一个 |
| `industry` / `sector_l1..3` | 行业（申万三级优先），显示层做下钻 |
| `reason` | 一句话为什么选它，算法自己的话 |
| `score` | 数值分，同算法内可比即可 |
| `rank` | 名次，缺省按数组顺序 |
| `tags` | `["三买","VWAP上"]` 这类标签 |
| `direction` | `long` / `short` / `watch`，默认 long |

顶层必须带 `algorithm` / `title` / `as_of`（**数据日期，不是运行时间**）/ `cadence`，
`note` 可选。`as_of` 只能是日期，不接受「今天」这种相对说法。

## 三、技能侧：SKILL.md 必填七节

1. **这是什么**：一句话说清算的是什么，不算什么。
2. **口径（别改）**：筛选顺序、权重、门槛、剔除规则，逐条写死。
3. **你的用法（研究员席位）**：一条可复制的命令。
4. **输出契约**：stdout JSON 的字段，与本文第四节一致。
5. **硬规矩**：至少包含「只报该席结论、不越权给买卖点」「as_of 必须念出来」
   「读不到就说读不到，不许凭印象补名单」。
6. **常见追问**：两三条最容易误读的地方。
7. **归口与产物**：算法在哪个仓/目录、跑一次写哪里。

## 四、探针 stdout 契约（面板侧）

```json
{"ok": true, "seat": "<algo>", "as_of": "YYYY-MM-DD",
 "picks": [{"code": "600549.SH", "name": "厦门钨业", "rank": 1, "score": 88.0,
            "reason": "...", "evidence": {"industry": "...", "tags": ["..."]}}],
 "meta": {"source": "<文件路径>", "title": "...", "cadence": "daily", "note": "...", "n": 2}}
```

- `picks` 为空且算法确实「今天没出票」→ `ok: true` + `note` 说明；**没接契约 ≠ 没出票**。
- 读不到文件 / 目录不对 → `ok: false` + `reason` 列出探过的路径。
- `code` 统一补交易所后缀（`600549.SH`），跨席去重才不会把同一只票算成两只。
- 择时类席位（不选股）只给 `stance`（`hold`/`flat`）与 `reason`，不出 `picks`。

## 五、席位与合并

- 一席一技能：`config/pick_panel.json` 的 `seats.<role>.skills[]`，`exec.cmd` 只允许
  `{repo}` / `{ctx}` / `{role}` / `{date}` / `{code}` 占位符，私有路径一律经 env 注入
  （`PICK_ROOT` / `PICK_FALLBACK_DIR` / `MAD_WS` / `GG_WS` / `CG_DIR`）。
- 合并层只做三件事：去重并集、`as_of` 一致性校验、候选池排序。
  **不用「共识度」当结论**——不同算法本来就不该重合，重合度低不是缺陷。
- 口径不同的 PEG / 估值字段不混排，各席保留自己的口径与单位。

## 六、可测性检查（交付前跑这三条）

```bash
python3 examples/pick_panel/picks_contract_probe.py --algo <algo> --root <case>
python3 examples/pick_panel/run_pick.py --seat <role> <该席 env>
python3 examples/pick_panel/run_pick.py            # 全席
```

注意：`skill_exec` 对 `(role, 技能名, cmd, env, date)` 做日缓存，改了配置或探针后
必须清 `.skill_ctx/<role>/cache/`，否则会命中旧结果（含旧的截断结果）。

## 七、能力边界（必须写进报告，不许含糊）

这套面板的字段分四类（2026-11-30 起接入财报，仍**没有**行业景气与竞争格局）：

| 类别 | 来源 | 能回答 | 不能回答 |
|---|---|---|---|
| 技术结构 | 各席自算（缠论/SMC/均线/VWAP） | 买点是否成立、中枢位置 | 公司值多少钱 |
| 卖方预期 | TuShare `report_rc` / 东财 F10 一致预期 | 别人在怎么改盈利预测、覆盖几家 | 财报是否真实、盈利质量 |
| 估值 | PE(TTM) / 前瞻 PE / PEG | 相对自身预期贵不贵 | 行业景气、订单、竞争格局 |
| 财报质量 | **AKShare `stock_financial_abstract`**（`fundamental_probe.py`） | ROE、毛利率、净利率、营收/净利同比、年报 OCF/净利、资产负债率、商誉占比 | 行业景气、订单、市占率、管理层 |

- DataHub 的 `data_hub/api/stocks.py` 只提供行情类接口 + 一致预期，**没有三表接口**
  （`fina_indicator` / `income` / `balancesheet` / `cashflow` 全仓零命中）；
  财报走 AKShare，是外部源，不是 DataHub。
- 财报口径三条硬规矩：①盈利质量只用**年报** `OCF/净利`（Q3 累计现金流季节性太强，
  实测会把移远、欧科亿这类误杀/误放）；②ROE 按报告期月数年化（Q3×4/3）后再比阈值；
  ③财报 `report_period` **不写进 `as_of`**，它跟行情日不同源，写进去会被数据日校验误判。
- 报告里禁止出现「基本面良好」「盈利质量高」这类无口径断言；要写就写
  「年报 OCF/净利 1.38、年化 ROE 15.4%、负债率 51%」这种可核对的话。