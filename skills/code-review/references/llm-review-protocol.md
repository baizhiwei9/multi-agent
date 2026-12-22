# 语义评审的证据门槛（llm_review 协议）

确定性检查由 `reviewer/review` 自己跑，0 token。**语义层**（`llm_review` 回调）过去只有
一个空钩子：谁都能往里塞结论，没人判它算不算数。这份协议规定语义结论怎样才能进入回执。

口径引自 pstack 的 `/interrogate`（`cursor/plugins/pstack/skills/interrogate/SKILL.md`，
MIT，作者 poteto）：adversary 的每条发现必须带可复现的命令与输出，主线程重跑后才采信；
没被证明的结论直接丢。本项目把它落成 `code_review.proof_gate`。

## finding 的 proof 字段

`origin="llm"` 的 finding 必须带：

```json
{
  "code": "logic_error",
  "severity": "error",
  "path": "pkg/cache.py",
  "start_line": 42,
  "existing_code": "if key in cache:",
  "proof": {
    "command": "python -m pytest tests/test_cache.py::test_evicted -q",
    "output": "1 failed"
  }
}
```

- `command`：在**被审仓根目录**下可重复执行的命令，不依赖 shell 管道或重定向
  （`_rerun_proof` 用 `shlex.split` 执行，不做 shell 展开）。
- `output`：该命令实际打印的关键片段；重跑时用前 120 个规范化字符做包含匹配。

## 三种处理

| 情况 | 处理 | `drop_reason` |
|---|---|---|
| 没有 `proof`，或缺 `command`/`output` | **丢弃** | `no_proof` |
| 有 proof，`rerun_proof=false`（默认） | 保留可读，标 `soft`，**不计入 verdict** | — |
| 有 proof，`rerun_proof=true` 且重跑输出对得上 | 保留，`proof.verified=true` | — |
| 有 proof，重跑输出对不上 | **丢弃** | `not_reproduced` |
| 命令跑不起来 / 超时 | **丢弃** | `proof_run_failed` / `proof_timeout` / `proof_command_unparsable` |

`soft` 的语义与审计官一致：能读、不参与 pass/suspect/fail，`merge_into_audit` 会把它
放进 `counts.soft`。回执的 `stats.proof` 给出 `{rerun, verified, unverified, dropped}`，
`notes` 里有一行「语义结论证据门槛：丢弃 N 条，M 条未重跑」。

## 什么时候开重跑

- 默认 **关**：重跑等于执行模型给的命令，属于有副作用的动作。
- 发布闸门、对抗式评审、或明确要求「结论要有证据」时，由调用方显式传：

```bash
python -m multi_agent.integrations.code_review \
  --repo . --from origin/main --to HEAD --rerun-proof --proof-timeout 60
```

- 只在被审仓根目录下执行、超时默认 60 秒、命令长度截断到 500 字符。
- 重跑失败不等于代码没问题，只等于**这条语义结论没被证明**；确定性检查照常出结论。

## 与对抗式评审的分工

`/interrogate` 那套「多个 adversary 各自找、按根因合并、报 dropped 计数」属于编排层：
`reviewer/plan` → `foreach review_group` → `reviewer/merge` 已经提供扇出与合并，
本协议只负责**合并时怎么判真**：

1. 每个 adversary 的 finding 进 `review_group` 时就过一遍 `proof_gate`（组级）。
2. `reviewer/merge` 再按字段门槛清一遍（防止外部直接喂 groups）。
3. 合并按 `(code, path, start_line)` 去重；同一根因的多条由分组阶段合并，不在这里猜。