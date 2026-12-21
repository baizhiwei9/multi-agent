# Claude Code subagent 适配示例

一个 lead 角色（`code-lead/delegate`）接收多个任务，按 capability 分发到不同的
Claude Code subagent 并发执行：

- `code-reviewer` ← `reviewer`（plan / review_group / merge / review）
- `code-tester` ← `tester`（run）

```bash
# 只看定义与清单（不调用模型）
python examples/claude_subagents/run_demo.py
# 写 .claude/agents/*.md
python examples/claude_subagents/run_demo.py --install --out .claude/agents
# 真调用 headless Claude 子代理（需要本机 claude CLI；会消耗模型额度）
python examples/claude_subagents/run_demo.py --run --repo /path/to/repo --since today
```

完整接口、权限默认值与 Hub 接法见 `docs/CLAUDE_SUBAGENTS.md`。
