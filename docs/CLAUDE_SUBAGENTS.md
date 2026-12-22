# Claude Code subagent 适配（claude_subagents）

## 背景：原来的“多个 sub agent”不是 Claude Code 子代理

框架里已有两种“多角色”：

- `RoleProject.role_specs()` + `AgentRuntime(roles=[...])`：一个进程 / 多个 Hub 角色；
- `examples/code_review/run_demo.py` 的多个 reviewer：起多个 `AgentRuntime` 进程抢 Hub
  任务，并发来自 Hub 调度。

它们都不等于 Claude Code 的 subagent（`.claude/agents/*.md` 或 `claude --agent`）。
仓库原本也没有 Claude Code 绑定；DSH 侧的 role worker 只认 DSH。本适配补上这块：

> DeepSeek Harness 侧的同构适配见 [`DSH_SUBAGENTS.md`](DSH_SUBAGENTS.md)
> （`dsh_subagents.DSHSubagentBridge`，跑 DSH SDK 独立会话）。

- 一个 **lead 角色**（默认能力/动作是 `<lead>/delegate`）接收一批任务；
- 每个任务按 `capability` 找到自己的 Claude Code subagent 定义；
- 在**不同的 `claude -p` 子代理会话**里并发跑，结果按输入顺序汇总；
- 每个子能力也可以单独挂到 Hub（如 `reviewer/plan`、`tester/run`），由 Hub 直接派单。

## 1. 生成 Claude Code subagent 定义

`code-review` 预设对应两个子代理：

| subagent | capability | actions | 默认工具 |
|---|---|---|---|
| `code-reviewer` | `reviewer` | `plan` / `review_group` / `merge` / `review` | Read, Grep, Glob, Bash |
| `code-tester` | `tester` | `run` | Read, Grep, Glob, Bash |

```bash
# 写 .claude/agents/code-reviewer.md 与 code-tester.md
multi-agent claude-agents --preset code-review --out .claude/agents
# 等价于：
python -m multi_agent.integrations.claude_subagents install \
  --preset code-review --out .claude/agents

# 只打印，不写文件；按项目角色生成（如 game-server，可只挑能力）
python -m multi_agent.integrations.claude_subagents install --preset code-review --print
python -m multi_agent.integrations.claude_subagents install \
  --project game-server --capability reviewer --capability tester --out .claude/agents

# 文件已存在且内容不同默认失败；确认覆盖才加 --overwrite
```

子代理 prompt 会要求走确定性执行入口，不手写/猜测评审结论；生成的文件不含凭据。
`--model` 可指定模型，`--tools "Read,Grep,Glob,Bash"` 可改工具集。

## 2. Runner：无交互启动一个 Claude Code 子代理

```python
from multi_agent.integrations import claude_subagents as cs

defs = cs.code_review_definitions()
runner = cs.ClaudeSubagentRunner(
    defs,
    cwd="/path/to/target/repo",        # 子代理会话的工作目录
    allowed_tools=cs.CODE_REVIEW_TOOLS,
    permission_mode="dontAsk",          # 只放行 allowed_tools；不跳过权限
    timeout_s=300,
)
out = runner.run(
    "code-reviewer",
    "plan 一下本次变更",                 # 通过 stdin 传给 claude
    definition=defs[0],                # 也可省略：按 agent 名查 definitions
)
# 成功：{ok: True, subagent, output, duration_ms, session_id, num_turns, total_cost_usd, ...}
# 失败：{ok: False, subagent, error: "timeout"|"claude_not_found"|"subagent_error"|
#        "invalid_json"|"nonzero_exit"|"bad_output"|..., detail, ...}
```

实现方式：`claude -p --output-format json --no-session-persistence --agent <name>
--agents '<json>'`，所有参数用列表传（不经过 shell），prompt 走 stdin；默认
`--permission-prompts none`，不传 `--dangerously-skip-permissions`。权限由
`allowed_tools` / `disallowed_tools` / `permission_mode` 显式配置。

- `structured_output` 优先于 `result`；`result` 默认严格要求合法 JSON（可
  `strict_json=False` 放宽，会兼容 ```json 围栏）。
- `is_error=true`、非零退出码、超时、命令缺失、非法输出都会变成 `ok=False` 的明确错误。
- 不带 `definition` 也可调用 Claude Code 内置 subagent（如 `Explore` / `general-purpose`），
  此时命令行不传 `--agents`。
- Runner 会把当前 multi-agent 仓库根目录前置进子进程 `PYTHONPATH`，所以子代理的 Bash
  在目标仓库 cwd 里仍能执行 `python -m multi_agent.integrations.claude_subagents exec`。

## 3. Bridge：lead 一个角色，扇出到多个能力 / 多个子代理

```python
from multi_agent.integrations import claude_subagents as cs

roles = [
    {"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"]},
    {"name": "tester", "actions": ["run"]},
]
defs = cs.code_review_definitions()
bridge = cs.SubagentBridge(
    roles,
    definitions=defs,
    cwd="/path/to/target/repo",
    runner_kwargs={"allowed_tools": cs.CODE_REVIEW_TOOLS,
                   "permission_mode": "dontAsk"},
    lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]},
    max_workers=4,
    max_tasks=32,
)

result = bridge.handlers()["code-lead"]["delegate"]({
    "tasks": [
        {"capability": "reviewer", "action": "plan",
         "params": {"repo_root": "/path/to/target/repo", "since": "today"}},
        {"capability": "tester", "action": "run",
         "params": {"repo_root": "/path/to/target/repo"}},
    ],
    "max_workers": 2,          # 可选；超过 bridge.max_workers 会被压回上限
}, {})
# {ok, lead, count, succeeded, failed, failed_indexes, max_workers, subagents,
#  results: [{index, capability, action, subagent, ok, output, error?, duration_ms}, ...]}
```

- 每个 task 对应一个独立的 Claude Code 子代理进程；不同 capability 走不同 subagent。
- `results` 保持输入顺序；某个 task 失败不会阻断其他 task，但汇总 `ok=False`、
  `failed_indexes` 会列出失败下标。
- task 级校验（缺 capability/action、参数不是对象、capacity 不在 lead 绑定范围、
  action 不存在、prompt 超过 `max_prompt_chars`）会作为该 task 的明确错误返回。
- `max_tasks` / `max_workers` 限制批量规模；`params.max_workers` 只能调小不能调大。

### 挂到 Hub（AgentRuntime）

```python
from multi_agent.client import AgentRuntime

rt = AgentRuntime(hub_url, "claude-code-lead", bridge.manifests(), token=token)
bridge.register(rt)      # 子能力 reviewer/plan… + lead/delegate
rt.start()
# client.submit("code-lead", "delegate", {"tasks": [...]}, wait=True)
```

只挂能力、不挂 lead 也可以：`SubagentBridge(roles, ...)` 不给 `lead`，
`reviewer/plan` 等 handler 收到任务后调用对应 subagent，成功时直接返回子代理输出的
`output` 对象（保持 pipeline 字段兼容，如 `verdict` 在顶层）；失败时返回
`{ok: False, error, detail, subagent, capability, action}`。

## 4. 子代理侧确定性执行入口

code-review / tester 子代理的 prompt 指向：

```bash
python -m multi_agent.integrations.claude_subagents exec \
  --capability reviewer --action plan --params-file - --json
```

- `--params-file -` 从 stdin 读 JSON；也可 `--params '{"repo_root": "..."}'`。
- `reviewer` → `code_review.run_action`（`review/diff/pr`、`plan/groups`、
  `group/review_group`、`merge/merge_review`）；`tester/run` → `repo_tests.run`；
  `tester/plan|run_shard|report|policy` → `release_test.run_action`（发布前测试闸门）。
- 参数非法返回 `{ok: false, error: "bad_params", ...}`；未知能力/动作同样返回 JSON 错误。
- 子代理不重写规则引擎：只把 `params` 传给确定性实现并原样返回其 JSON 输出。

## 5. 把 Claude Code 注册到 Hub（出站 attach，不推绑定器）

Claude Code 所在机器不需要向 Hub 发绑定器文件：面板「接入与注册」或
`multi-agent attach --preset claude` 会出站注册、心跳、长轮询领任务：

```bash
multi-agent attach --hub http://127.0.0.1:8787 --id research-a \
  --preset claude --role analyst:brief --slots 1 --concurrency 1 \
  --command "claude -p --output-format json" --token "$MULTI_AGENT_TOKEN"
```

任务说明走 stdin，stdout 的 `{"result": "..."}` 整理成 `{"text": ...}` 回传；
同一套 attach 也支持 Codex / OpenClaw（龙虾）/ Hermes / DSH / 自定义命令，
见 [`ATTACH.md`](ATTACH.md)。本节是“一个 Claude Code 进程挂成一个 Hub Agent”；
上文 Runner/Bridge 是“一个 lead 在进程内并发起多个 `claude -p` 子会话”。

## 6. 代码位置与测试

- `multi_agent/integrations/claude_subagents.py`：定义生成、Runner、Bridge、exec/install CLI。
- `multi_agent/cli.py`：`multi-agent claude-agents` 子命令。
- `tests/test_claude_subagents.py`：假 `claude` 可执行脚本 + FakeRunner，不调用真实模型。
- 示例：`examples/claude_subagents/run_demo.py`。

```bash
python -m pytest tests/test_claude_subagents.py tests/test_code_review.py tests/test_game_server.py -q
```
