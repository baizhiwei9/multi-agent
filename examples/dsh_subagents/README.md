# DeepSeek Harness subagent 适配示例

一个 lead 角色（`code-lead/delegate`）接收多个任务，按 capability 分发到不同的
DSH SDK 子代理并发执行：

- `code-reviewer` ← `reviewer`（plan / review_group / merge / review）
- `code-tester` ← `tester`（run）

```bash
# 只看定义与清单（不调用模型）
python examples/dsh_subagents/run_demo.py
# 真调用 DSH 子代理（需要本机 dsh CLI、可用的 sdk profile；会消耗模型额度）
python examples/dsh_subagents/run_demo.py --run --repo /path/to/repo --since today
```

完整接口、权限默认值、Hub 接法与限制见 `docs/DSH_SUBAGENTS.md`。
