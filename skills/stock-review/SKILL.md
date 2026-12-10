---
name: stock-review
description: >-
  生成「今日股市收评」类多栏目日报——含指数全景、涨跌家数与涨跌停、两融、ETF 净申购、
  估值、申万行业与同花顺概念、机构观点、市场相位与风险预算（14 因子三层打分、四档仓位）、
  两套红线（原报告六条 + data_hub 三条）与明日执行清单，输出单文件 HTML。
  当用户说「出今日股市收评」「股市点评」「复盘日报」「带相位/风险预算/仓位的收评」
  「按那 52 页报告的格式出一份」时使用。也用于把收评拆成多 agent 分章协作（每章一个 worker）。
  不用于单只个股深度、盘前预测、选股名单（那些走 stock-report / 选股类技能）。
---

# 股市收评（stock-review）

把「今日大盘读数 + 相位判断 + 仓位纪律」做成一份 12 章、可归档可推送的单文件 HTML 日报。

## 一、它解决的三个问题

1. **读数不靠人记**：指数、涨跌家数、涨跌停、两融、ETF 份额、估值、行业、概念、机构观点全部脚本取数，口径写在附录里。
2. **判断不靠感觉**：市场相位用 `data_hub/risk`（14 因子、三层权重、四档、一票否决），不是随手写「谨慎乐观」。
3. **纪律不靠记性**：两套红线逐条判、逐条给动作，触发哪条就减哪块仓位。

## 二、快速用法

```bash
python scripts/stock_review.py all --date 20261210 --out-dir out
# 产物：out/collect_20261210.json / out/risk_20261210.json / out/收评_20261210.html
```

分段重跑（某一章口径要改时只用重跑那一段，不重取全量）：

```bash
python scripts/stock_review.py collect --date 20261210 --out-dir out   # 纯取数
python scripts/stock_review.py risk    --date 20261210 --out-dir out   # 纯评分 + 六条红线
python scripts/stock_review.py render  --date 20261210 --out-dir out   # 只排版，不产生数字
```

- 依赖 `datahub-multi-tier`：默认向上探测，找不到用 `--dh-root` 或 `DH_ROOT`。
- tushare **必须走代理**（`get_tushare_pro(use_proxy=True)`，特征：直连报 token 错）。脚本已内置，勿改成直连。
- 无 GUI 环境：只落 HTML 文件，不弹窗、不截图。

## 三、报告骨架（12 章 + 附录 A）

| 章 | 内容 | 表号 | 主要来源 |
|---|---|---|---|
| 01 | 一页纸摘要（4 张 KPI 卡 + 两套红线计数） | — | 全部 |
| 02 | 指数全景与量能分位 | 表 2-1 | index_daily |
| 03 | 涨跌家数与涨跌停 | — | daily + stk_limit |
| 04 | 两融余额 | 表 4-1 | margin（T+1） |
| 05 | 汇金口径 12 只 ETF 净申购 | 表 5-1 | fund_share × fund_daily |
| 06 | 主要宽基 PE / PB | 表 6-1 | index_dailybasic |
| 07 | 申万一级行业涨跌前/后十 | 表 7-1/7-2 | 申万 |
| 08 | 同花顺概念（885/886） | 表 8-1/8-2 | ths_index + ths_daily |
| 09 | 机构观点（策略 + 个股研报） | 表 9-1/9-2 | 东财 reportapi |
| 10 | 市场相位与风险预算 | 表 10-1 + 档位表 | data_hub/risk |
| 11 | 两套红线与明日执行清单 | 表 11-1/11-2 | 原报告表 12-5 + rules.py |
| 12 | （可选）政策与事件 | — | 仅在有通稿源时填，**没有就留空** |
| 附录 A | 口径与数据源 | — | — |

章节标题、表号、措辞的详细约定见 `references/format.md`。

## 四、multi-agent 编排（本章的「分任务角色」）

收评天然可拆：**每章 = 一个 worker，成稿 = 一个 editor**。三段式脚本是「单进程 fallback」，agent 编排是「并行加速版」，两者产物必须一致。

```
planner（必须用大模型，最贵的那档）
  ├─ 定：本期哪些章必须有、哪些允许缺（缺要指明「未取到」而非跳过）
  ├─ 定：每章的验收清单（必须出现哪几个数、表号、方向词）
  └─ 输出 tasks.json：{chapter, worker_prompt, required_fields[], accept[]}
        ↓
workers（按 tasks.json 并行，可同章多跑取最优）
  └─ 每章交一个 chapter_<NN>.json（只含本章字段，不写 HTML、不改仓库）
        ↓
editor（统一编号与渲染，不产生新数字）
  └─ 合并 → 表号顺排 → 缺项渲染「未取到」→ 输出 收评_<date>.html
        ↓
verifier（独立一席，只看产物与 planner 的 accept 清单）
  └─ 逐条 satisfied / unsatisfied / unverifiable，unsatisfied 打回对应 worker
```

**为什么 planner 用大模型**：拆章不是机械切分——要判断「今天该多写情绪还是多写资金」「哪章数据可能缺、缺了怎么在正文里说清」，这一步错了后面全错，所以最贵的思考放在这里。workers 与 editor 用中等模型即可，verifier 用与 planner 同档以避免同源自证。

**worker 交付契约**（硬）

```json
{"chapter": "04", "title": "杠杆资金：两融余额",
 "tables": [{"no": "4-1", "head": ["项目", "读数"], "rows": [["融资融券余额", "22,278.65 亿"]]}],
 "text": "一段不超过 120 字的本章结论",
 "missing": ["rqye 未取到：接口空返回"],
 "sources": ["tushare margin trade_date=20261210"]}
```

- 只准交 JSON，**不准交 HTML、不准改仓库、不准做 git 操作**。
- `missing` 非空时，`text` 里必须有一句说明缺什么、影响哪个结论；不准用 0 或估算顶上。
- 数值字符串保留千分位与单位，editor 不做二次四舍五入。

**verifier 的验收口径**：planner 的 `accept` 是唯一依据；「内容更丰富」「写得更好」不构成打回理由。产物若与 `collect_*.json` 数值不一致，以 JSON 为准。

## 五、硬规矩（违反即返工）

1. **不编数**：任何取不到的项渲染「未取到」，不填 0、不估算、不用相邻日替代。
2. **跨源只讲方向**：申万 31 ≠ Wind 38 ≠ 同花顺 90+，并列标注，不取均值、不混算。
3. **两套红线不合并**：六条是点位/资金阈值型（管减仓），库层三条是估值/广度型（管仓位上限），并列呈现。
4. **概念栏名随事实**：全涨写「无一为负」，有跌写「仅 N 个概念下跌」，不硬套固定标题。
5. **概念只用 885/886**：875 旧码已废（同名概念方向相反），883 宽基样本、865/864 停更，不得混用；新浪概念同名反向，禁止补值。
6. **停发指标不进模型**：below_book / sw_up / new_accounts 等官方停发项不进打分、不估算，附录登记「未使用」。
7. **风险引擎缺失不猜档位**：`market_risk_score` 不可用时，正文写「风险引擎未返回」，不给档位、不给仓位上限。
8. **缺数据不等于 ok**：脚本任何一段失败要在 stderr 显式报出，不能静默出半份报告。

## 六、交付前自检

- [ ] 12 章齐全（政策章无源可空，但要在附录说明「无通稿源」）
- [ ] 表号连续、无跳号；表头与行数对得上
- [ ] 一页纸 4 张 KPI 与正文数值一致
- [ ] 两套红线计数与表 11-1/11-2 一致
- [ ] 所有「未取到」项在附录 A 有对应说明
- [ ] HTML 单文件、无外链、打印样式可用

## 七、目录

```
skills/stock-review/
├── SKILL.md
├── references/format.md      # 章节与表号规范、措辞约定
└── scripts/
    ├── stock_review.py       # collect / risk / render / all
    └── html_render.py        # 纯排版，不产生数字
```