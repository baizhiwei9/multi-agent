# 探索（explore）：默认关闭、提示词可开、与角色无关

一句话：**引擎在研究员应用里，框架只管规范与闸门**。研究一只药、一段游戏玩法、一条策略的
收益，用的都是同一套「选择 → 扩展 → 评估 → 剪枝 → 回溯」。应用只提供两个函数，
不需要为每个领域重写探索逻辑。

代码：`multi_agent/projects/researcher/exploration.py`（引擎）、
`multi_agent/projects/researcher/plan_search.py`（计划空间），
示例：`examples/exploration_search/run.py`（策略收益 / 药物研究两个域）。

为什么不在框架层：debate 这类应用是多轮对话，不需要树；框架不该让所有应用背一棵
不用的树。框架留 `contract`（目标契约）/ `hypothesis`（假设证伪）/ `closure`（收口）
这些**规范与闸门**——任何应用都该守，但它们不替你做搜索。

---

## 1. 为什么不做成"投资研究角色"

探索的机制跨领域完全相同：派生候选、用硬验证器打分、剪掉不行的、把分数回传、
换个方向再试。差别只在"候选长什么样、怎么算分"。把探索写进某个角色，就等于
每换一个领域重写一遍试探顺序和预算。

所以：**机制在框架，领域在参数**。

## 2. 怎么打开（默认关）

```python
{"explore": {"enabled": true, "breadth": 3, "depth": 2, "max_evals": 12}}
{"explore": {"from_prompt": true}}      # 显式允许后，才由提示词决定（默认 false）
```

`resolve(params, goal)` 的判定顺序：

| 情况 | 结果 |
| --- | --- |
| `explore.enabled=true` | 开，`triggered_by="params"` |
| 显式 `from_prompt=true` 且 `goal` 命中意图词 | 开，`triggered_by="prompt"`，`trigger_words` 记命中的词 |
| `from_prompt=false` 且没显式开 | 关，`reason` 说明怎么开 |

默认只认手动开关：不写 `from_prompt` 时，提示词里出现意图词也**不会**自动打开。
意图词见 `TRIGGERS`（"探索/穷举/扫参/找最优/是不是能更好/explore/search/…"）。
命中只是**开开关**，不替调用方决定探多深——预算仍由参数给。

## 3. 两个函数就是全部领域适配

```python
def expand(spec, k, node) -> list[spec]:   # 从当前节点派生 ≤k 个候选
def evaluate(spec) -> {"ok": bool, "score": float, "reasons": [...]}
```

`evaluate` 必须是**硬验证器**：回测脚本、assay 结果、能跑的测试、`validate+audit`。
只能是 LLM 自评时，探索就是在自嗨——宁可不接。

没有 `expand`/`evaluate` 时 `search()` 直接抛 `ExploreError`；`evaluate` 抛异常
则把该候选标 `pruned=True` 并记原因，**不吞成"合格"**。

## 4. 五个动作分别做了什么

| 动作 | 实现 | 说明 |
| --- | --- | --- |
| 选择 | `_pick` + `_ucb` | 没探过的候选优先；其余按 `value + c·√(ln N / n)`，高分且未探够的优先 |
| 扩展 | 调 `expand(spec, breadth, node)` | 每次最多 `breadth` 个候选，写在 `node["children"]` |
| 评估 | 每次候选一次 `evaluate` | 成本按评估次数算（`max_evals` 硬闸），不猜 token |
| 剪枝 | `ok=False` 或 `score < prune_below` | 剪掉的不进待展开表，不再产生后代 |
| 回溯 | `_backprop` | 分数沿父链回传，父节点 `visits/total/value` 更新 |

收口原因写在 `stats.stopped`：`budget`（评估用尽）/ `timeout`（软闸）/ `exhausted`
（没得探）/ `no_candidates`（expand 给不出候选）。

## 5. 预算：先小后大

`breadth` 1–12、`depth` 1–6、`max_evals` 1–500、`timeout_s` 1–86400、`ucb_c` 0–10。
越界或类型不对直接抛错——预算被静默改小比报错危险。

建议起手：`breadth=3, depth=2, max_evals=12`。LLM 参与的 `evaluate` 一轮就够贵了，
先看 `format_tree()` 的树形，再决定要不要加深。

## 6. 和现有机制的分工

- `plan_graph.sample()`：出 N 份计划，**验后选一份**，一层，选完结束；
- `plan_graph.refine()`：一份计划验不过，把错误清单回灌重出，最多 2 轮；
- `plan_search.search()`（研究员应用）：把"合格且高分"的计划再派生变体，**分数回传、剪枝、加深**；
- `coordinator` 的 `reflow`：执行期审计判不过，把步骤打回 pending 重做（管流程，不管搜索）；
- `guard` / `adjudicate`：硬验证器，给探索当打分函数用。

一句话：`sample` 是广度一眼，`search` 是逐步加深，`reflow` 是执行期返工。

## 7. 边界

- 不做前向模拟（rollout）：LLM 不是围棋，全量推演成本撑不住，刻意省掉；
- 不做自博弈训练闭环：那是训练侧的事，这里只管一次任务的搜索；
- 不保证全局最优：UCB 有探索强度 `ucb_c`，预算小的时候可能没探到更好的分支；
- 结果只对 `evaluate` 的可信度负责：验证器软，结论就软。

## 8. 运行

```bash
python -m pytest tests/test_exploration.py -q     # 21 条
python examples/exploration_search/run.py          # 两个领域的树与最优
```