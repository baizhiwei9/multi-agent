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