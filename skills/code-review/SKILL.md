---
name: code-review
description: 发布前/合并前对本次变更集做代码评审（reviewer/review 或 CLI），fail/suspect 阻断发布
tags: review, release, gate, code, changeset
---

# 发布前代码评审（只审本次变更集）

## 什么时候用

- 每次发布、合并、提交 PR 之前；只审本次改动，不重审全仓。
- Hub 上执行：`reviewer/plan` → `foreach review_group` → `reviewer/merge`。
- 命令行 / CI：`python -m multi_agent.integrations.code_review`。

## 先问用户：要不要开大模型增强

收到「审一下代码」时先用一个选择问用户，不默认开：

- **只用确定性规则**（0 token，默认）：结构红线、注释审计、语法/密钥，给行号、可复算。
- **开大模型增强**（吃 token）：语义评审；每条结论必须带 `proof.command` + `proof.output`，
  没证据的直接丢弃。要计入 verdict 还得加 `--rerun-proof`。

```bash
# 默认：确定性层
python -m multi_agent.integrations.code_review --repo . --from origin/main --to HEAD

# 开增强（语义结论标 soft，不改 verdict）
python -m multi_agent.integrations.code_review --repo . --from origin/main --to HEAD --llm

# 开增强且重跑证据（对得上才计入 verdict）
python -m multi_agent.integrations.code_review --repo . --from origin/main --to HEAD --llm --rerun-proof

# 显式关（CI 用）
python -m multi_agent.integrations.code_review --repo . --from origin/main --to HEAD --no-llm
```

终端里不加模式参数会打印 `[1] 确定性 / [2] 大模型增强` 让用户选，回车默认 1；
非交互环境默认关，可用 `MULTI_AGENT_REVIEW_LLM=on|off|ask` 固定。
模型没配好时直接报错退出（码 2），不会悄悄退回确定性检查。

## 必须做的步骤

1. 明确窗口：`workspace`（未提交改动）、`range`（base..head）、`commit`（单个提交）或
   `since`（时间窗内提交合成一个变更集）。发布闸门优先用 `range` 或固定 commit，
   避免评审过程中代码继续变化。
2. 跑评审：

   ```bash
   python -m multi_agent.integrations.code_review \
     --repo /path/to/repo --from origin/main --to HEAD --json
   ```

   分组级并行按规模自动选择（`--concurrency` 默认 4；`--executor auto|process|thread|serial`）。
   `auto` 只在确定性检查且组数 ≥ 8、变更行数 ≥ 5000 时才用进程池（小变更集上进程池启动
   与 pickle 开销更大）；有 `llm_review` 回调（不可跨进程 pickle）或在 daemonic 进程内时
   自动回落线程池。回落原因写在 `stats.executor_note`。进程池默认显式使用 `spawn` 启动方式
   （可用 `--start-method spawn|fork|forkserver` 覆盖），避免多线程进程 fork 的告警/死锁风险。

   运行 `reviewer/plan` 时要把 `base/head/since/mode/include_workspace` 传到每个
   `review_group`，并把 plan 的 `snapshot_hash` 一起传；`reviewer/merge` 要同时接收
   `groups` 和 `plan`。`review_group` 返回 `diff_changed` 说明窗口漂移，必须重新 plan。
3. 判读结论：
   - `verdict=pass` 才放行；
   - `verdict=suspect` 或 `fail` 阻断发布；
   - 检查 `complete`、`failed_groups`、`missing_groups`；出现 `review_incomplete`
     不得当作通过；
   - 每条 finding 按 `where` / `existing_code` 落到新增行再修。

## 语义评审的证据门槛（llm_review）

默认 0 token 只有确定性检查。要接语义评审，finding 必须带 `proof.command` + `proof.output`，
否则在 `review_group` / `merge` 阶段直接丢弃；默认不重跑，结论标 `soft` 不进 verdict；
发布闸门用 `--rerun-proof` 重跑后才算 `verified`。完整协议见
[`references/llm-review-protocol.md`](references/llm-review-protocol.md)（口径引自 pstack
的 `/interrogate`，MIT，见 `docs/THIRD_PARTY_NOTICES.md`）。

`stats.proof` 给出 `{rerun, verified, unverified, dropped}`；`notes` 里有一行证据门槛汇总。

## 结构红线与注释审计（确定性）

- `file_crosses_1000`：本次改动把文件推过 1000 行（拆之前不再长）。
- `branch_pileup`：同一处新增 ≥3 个分支且没有新增函数（特例塞进老路径）。
- `thin_wrapper`：只做转发的薄包装。
- `suppression_no_reason`：`# noqa` / `# type: ignore` / `eslint-disable` 没写错误码也没写理由。
- `long_justification`：超长辩解注释（能写成结构约束就别写散文）。

口径分别引自 pstack 的 `thermo-nuclear-code-quality-review` 与 `comment-sicko`（MIT）。

## 绑定 Claude Code subagent（可选）

要把 `reviewer` / `tester` 接到 Claude Code 的 subagent 上：

```bash
# 生成 .claude/agents/code-reviewer.md + code-tester.md
python -m multi_agent.integrations.claude_subagents install \
  --preset code-review --out .claude/agents
```

一个 lead 角色可把一组任务扇出到多个能力/子代理：

```python
from multi_agent.integrations import claude_subagents as cs
roles = [{"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"]},
         {"name": "tester", "actions": ["run"]}]
bridge = cs.SubagentBridge(roles, definitions=cs.code_review_definitions(),
                           lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]})
out = bridge.handlers()["code-lead"]["delegate"]({"tasks": [
    {"capability": "reviewer", "action": "review_group", "params": {...}},
    {"capability": "tester", "action": "run", "params": {"repo_root": "/repo"}},
]}, {})
```

子代理 prompt 会调用确定性入口
`python -m multi_agent.integrations.claude_subagents exec --capability reviewer ...`，
不得手写 findings/verdict。用法与权限默认值见 `docs/CLAUDE_SUBAGENTS.md`。

## 硬边界

- 只读评审：不改代码、不改配置、不联网。
- 没有 `repo_root`、仓库不是 git、`mode=range` 缺 `base` 都是**失败**，不是“无变更”。
- 默认 0 token，只有确定性规则；未配置 `llm_review` 时不要声称做过语义评审。
- `secret_path` 永远不进入模型；`include` 只用于放行检查，不是安全白名单。
- 报告/审计合并时要保留审计的 `soft` 语义，review 失败或缺失分片必须让结论至少为
  `suspect`。
