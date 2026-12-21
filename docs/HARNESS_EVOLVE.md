# Harness 自进化：profile 版本化 + 探针 A/B + 人拍板

一句话：**代码负责算和摆证据，模型只负责翻译成人话，存不存由人拍板。**
三者职责不重叠，本规范把这条边界写成可判定的规则。

代码：演进循环（`probe.py` / `compose.py` / `experience.py` / `evolve.py`）已迁至
`ak-harness` 仓库的 `ak_harness/evolution/`；本仓 `multi_agent/frameworks/harness/`
只保留 `profile.py`（`HarnessProfile` / `ProfileError` / `FIELDS`），且不反向依赖 `ak_harness`。

来源：Google Research Harness²（arXiv:2610.14224）的「参照执行 → 双编辑器提案 →
探针行为 diff → 组合器裁决 → 经验入池」。我们只搬机制，不搬「Agent 在线改代码」——
本仓外壳主要是 Python 实现，运行期自改要过 CI/PR，做不到也不该做。

---

## 1. 三个对象，别混成一个

| 对象 | 是什么 | 变化频率 | 谁产生 |
| --- | --- | --- | --- |
| `HarnessProfile`（H） | 外壳配置：步骤顺序、prompt 片段、规则表引用、工具白名单、护栏预设、阈值 | 几周一次，人工或半自动 | 人合入 |
| 候选 profile | 某次任务里由编辑器产出的副本 | 每次开 evolve 都有，跑完即弃 | 编辑器（模型） |
| 经验条目 | 「什么场景下改了什么、凭什么算更好」 | 只在裁决通过且人确认时新增 | `compose` 判定 + 人点头 |

**profile 是配置的版本，不是运行的日志。** 跑一百次也只有一份 H；
不要「每次运行存一份当前配置」，否则 diff 全是 prompt 措辞噪声，回滚时不知道回哪个。

**经验不是每次运行都存。** 参照跑不写、退回 H₀ 不写、批量模式不写；
只有「探针判更好 + 人确认」才写一条。

## 2. 判定「有效」靠什么

风控研究的结论对不对，要等业务验证；拿它当判据，循环永远等不到答案。
所以判据落在**过程量**上，同一任务、同一输入重跑可复现：

| 指标 | 取数 | 角色 |
| --- | --- | --- |
| 假设存活率 | `hypothesis_ledger`：进验证且未被推翻 / 提出总数 | **质量闸门**，不许下降 |
| 证据覆盖率 | 报告结论能追到数据行 / 结论总数 | **质量闸门**，不许下降 |
| 执行步数 | coordinator 步数 | **效率触发器**，须 ≤ 基线 × 0.85 |
| guard reflow 次数 | guard verdict 记录 | **效率触发器**，须 ≤ 基线 × 0.50 |

判定顺序（`compose()` 实现）：

1. 任一侧指标为 `None`（没提假设、没写结论）或基线为 0 → `retain`，理由 `insufficient_signal`。
   **不给 0 分兜底**，判不了就退回。
2. 任一质量指标下降 → `retain`，理由 `quality_drop:<指标>`。
3. 两项效率指标都没明显改善 → `retain`，理由 `no_efficiency_gain`。
4. 以上全过 → `candidate_better`。

阈值 0.85 / 0.50 是起点不是真理：拿最近 20 次同类任务把四个量拉出来看波动带，
阈值设在带外。否则同一份 profile 跑两次会判出两个结果。

**边界**：这套只测过程质量，不测结论正确性。方向性错误靠两条兜：
留一批「结论已被业务确认」的回归 study（新 profile 必须在其上结论不变），
以及每次入池时人抽看一份报告。

## 3. 谁在什么时候动手

| 动作 | 谁做 | 频率 |
| --- | --- | --- |
| 提案候选改动 | 编辑器（模型） | 每次 `--evolve` |
| 判定有效、生成待确认条目 | `compose` + `propose`（代码） | 每次裁决为 `candidate_better` |
| 决定存不存 | **人**（确认回调） | 每次被询问 |
| 把经验合入 H₀ | **人**（过目后提 PR） | 几周一次 |
| 提示模型「记得存经验」 | 谁都不做 | 永不 |

不要在提示词里写「任务完成后请总结有效经验并写入」——那等于把「存不存」交给
模型的自我评价，它会每次写一条「本次任务顺利完成」，经验库迅速被稀释。

## 4. 四条硬规则

1. **只有 `candidate_better` 才询问**；`retain` 静默丢弃，不打扰人。
   否则每次运行都弹一次，人会很快学会无脑点「不存」，机制失效。
2. **默认不存**：`commit(approved=True)` 必须显式传入。超时、无响应、
   非交互（CI、跑批）一律按不存处理并留痕。
3. **摘要不许下判断**：模型补的「改动说明」要过 `check_wording()`，
   命中「建议 / 值得 / 很有效 / 应该存」等词直接 `ExperienceError`。
   提示文案的事实段（指标对比、变动字段、轨迹 id）由模板渲染，不可改。
4. **丢弃也留痕**：`discarded.jsonl` 只记 decision 侧信息、指标、轨迹 id，
   不记摘要与内容，方便日后回看「当时为什么没存」。

「适用边界」字段由人填/改，不接受模型自拟的「适用于大多数任务」。

## 5. 两种模式

- `batch`（默认）：只跑探针、只出报告，不提案、不询问、不写经验。适合跑批、CI。
- `interactive`：裁决通过才问人；回调返回 `None` / 假值 / 抛异常，都按不存。

默认设成 `batch` 是刻意的：交互模式会阻塞等人，必须由调用方显式选择「我要停下来问人」，
不能在批量任务里意外卡死。

## 6. 怎么用

```python
from ak_harness.evolution import (
    ExperiencePool, HarnessProfile, run_evolve,
)

baseline = HarnessProfile.load("harness/research/profile.json")
pool = ExperiencePool("var/harness-experience")

report = run_evolve(
    task_key="risk_control_study",
    baseline=baseline,            # H₀，循环里只读
    task=study,                   # 任务输入（必须可重放）
    runner=run_study_once,        # (profile, task) -> BehaviorTrace
    editors={"invariant": inv_editor, "domain": dom_editor},
    pool=pool, mode="interactive",
    confirm=lambda question: input(question + "\n> "),   # 人拍板
    summaries={"invariant": "把对账约束从 verify 前移到 explore 规则表"},
)
print(report.summary())
```

`runner` 负责把一次真实执行折成 `BehaviorTrace`：
步数、重跑次数、reflow 次数、假设数/存活数、结论数/有依据数。

## 7. 什么任务不该开

探针依赖「可重放 + 有可算的过程信号」。以下不要开：

- 日报、推送、取数类：跑一次发一次，时间戳还变，重放出来的 diff 无意义；
- 没有结论证据链的任务：覆盖率恒为 `None`，只会落到 `insufficient_signal`；
- 输入依赖实时外部数据的任务：两次跑的输入不同，diff 里混进与 profile 无关的噪声。

## 8. 与现有机制的关系

- 护栏：复用 `multi_agent/guard.py`（机械验收），不另造一层；
- 偷懒审计：`frameworks/research/laziness.py` 是**事后静态检查**，本框架是**重跑对照**，
  两者互补，不合并；
- 经验库：条目可回放到 profile 副本（`apply_experience`），默认拒绝回放 `rules_ref`
  ——规则表换版本属于升级，不属于「这条经验适用」。

## 9. 已知限制

- 探针按顺序跑两边，不并发：并发会引入资源竞争，让差异里混进无关噪声；
- 一次进化只有 k=1（每个编辑器一个候选），未实现 k>1 的多候选搜索；
- `coordinator` 多依赖 join 的结果合并语义未在本框架内依赖，`runner` 由调用方适配。