# DeepSeek Harness subagent 适配（dsh_subagents）

`dsh_subagents` 是 `claude_subagents` 的 DSH 对应实现：一个 Hub 角色可以把
一批任务扇出到多个 DSH 子代理，并发执行，并按输入顺序汇总结果。

## 工作方式

- 每个 task 启动一个独立的 `dsh --profile sdk` 进程；
- 通过 DSH SDK 的 stdio NDJSON JSON-RPC 协议完成
  `initialize → session/prompt → session/wait → shutdown`；
- 角色 prompt 与任务 JSON 作为会话输入，模型/工具/权限由 DSH profile 决定；
- 结果按 task 输入顺序返回；失败的 task 不阻断其他 task，汇总 `ok=false` 并列出
  `failed_indexes`；
- 最终回答默认严格解析为 JSON（`strict_json=False` 可放宽为文本）。

这是**独立会话**，不是 DSH 原生 in-process 子会话：
它不复用父会话上下文，也不会出现在父会话的 subagent 树里。需要共享父会话上下文
和原生 `send_message` 续聊时，仍应使用 DSH 自己的 `subagent` 工具；需要 Hub 侧
批量派活、独立进程和结果归并时用本适配。

## 前提

- 本机有可启动的 DSH CLI，且 `dsh --profile sdk` 能使用宿主自己的模型凭据；
  首次使用会初始化 `$DSH_HOME/profiles/sdk`，需要 `$DSH_HOME` 可写。
- 默认 provider/model 为 `deepseek-official` / `deepseek-flash`，可通过 runner
  参数或 `model` 覆盖。
- 模型端点由 SDK profile 自己决定。若 web profile 显式配置了
  `llm-deepseek.baseURL`，SDK profile 也应保持一致；同时留意启动环境里的
  `DEEPSEEK_BASE_URL`（例如 DeepSeek Messages API 的
  `https://api.deepseek.com/anthropic`），它会覆盖 profile 的默认端点。
- 权限沿用 DSH profile 与 `DSH_PERMISSION_MODE`；默认不绕过沙箱，也不默认传
  `danger-full-access`。无人值守会话没有审批应答器，需要审批的操作会明确失败；
  由部署方显式配置权限或 approval 策略。
- 子进程会写 `$DSH_HOME/sessions`；如果从 DSH 的 sandbox 内启动 bridge，需确保
  该目录可写（通常由外部 Hub worker 进程启动更合适）。

## Runner

```python
from multi_agent.integrations import dsh_subagents as ds

defs = ds.code_review_definitions()
runner = ds.DSHSubagentRunner(
    defs,
    cwd="/path/to/target/repo",
    provider="deepseek-official",
    model="deepseek-flash",
    permission_mode="workspace-write",   # 可选，映射到 DSH_PERMISSION_MODE
    timeout_s=300,
)
out = runner.run(
    "code-reviewer",
    "## 当前任务\n" + '{"capability":"reviewer","action":"plan","params":{...}}',
    definition=defs[0],
)
# 成功：{ok: True, subagent, output, session_id, duration_ms}
# 失败：{ok: False, subagent, error: "timeout"|"dsh_not_found"|"subagent_error"|
#        "nonzero_exit"|"empty_output"|"invalid_json"|"turn_failed"|..., detail}
```

错误会明确返回，不会把失败伪装成空结果。`session_id` 便于在 DSH 侧定位该子会话。

## 多轮续聊：DSHChatSession

`DSHChatSession` 保留同一个 DSH SDK 进程和 `sessionId`，可以多次 `prompt()`，
把上一轮评审/测试发现作为下一轮输入继续修。它不是每轮新建子会话；`prompt()` 返回
`{ok, text, error?, detail?, session_id, turn, duration_ms, subagents}`；其中
`subagents.started/finished` 来自 DSH SDK 的原生 `subagent.started/finished` 通知
（父子 `parentSessionId/childSessionId`、子 Agent 状态与末尾总结），可以据此画
Supervisor → 子 Agent 的 DAG。Server Develop 页面（以及 `run_demo.py --dsh`）用它在
同一 Supervisor 会话里完成「开发 → 打回 → 再修」。

```python
from multi_agent.integrations.dsh_subagents import DSHChatSession

s = DSHChatSession(cwd=repo, permission_mode="workspace-write",
                   provider="deepseek-official", model="deepseek-flash").start()
try:
    first = s.prompt("实现需求……")
    second = s.prompt("评审发现问题，请继续修：" + findings)
finally:
    s.close()
```

首次启动 SDK profile 会加载会话存储/模型列表，可能比后续轮次慢；默认权限仍沿用
DSH 的权限策略，不绕过沙箱，也不把凭据写进命令行。

## Bridge：lead 角色扇出到多个 DSH 子代理

```python
from multi_agent.integrations import dsh_subagents as ds

roles = [
    {"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"]},
    {"name": "tester", "actions": ["run"]},
]
defs = ds.code_review_definitions()
bridge = ds.DSHSubagentBridge(
    roles,
    definitions=defs,
    cwd="/path/to/target/repo",
    runner_kwargs={"permission_mode": "workspace-write",
                   "provider": "deepseek-official",
                   "model": "deepseek-flash"},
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
    "max_workers": 2,
}, {})
# {ok, lead, count, succeeded, failed, failed_indexes, max_workers, subagents,
#  results: [{index, capability, action, subagent, ok, output, error?, duration_ms}, ...]}
```

`DSHSubagentBridge` 复用 `SubagentBridge` 的校验：lead 只能绑定已声明的
capability；每个 capability 必须且只能绑定一个 subagent 定义；`max_workers` /
`max_tasks` 有上限；`params.max_workers` 只能调小。

## 挂到 Hub

```python
from multi_agent.client import AgentRuntime

rt = AgentRuntime(hub_url, "dsh-code-lead", bridge.manifests(), token=token)
bridge.register(rt)
rt.start()
# client.submit("code-lead", "delegate", {"tasks": [...]}, wait=True)
```

不挂 lead 也可以：`DSHSubagentBridge(roles, ...)` 只注册 `reviewer/plan`、
`tester/run` 等能力，每个 handler 收到任务后调用一个 DSH 子代理。

## 子代理侧确定性执行入口

`code_review_definitions()` 生成的 `reviewer` / `tester` prompt 指向：

```bash
python -m multi_agent.integrations.dsh_subagents exec \
  --capability reviewer --action plan --params-file - --json
```

- `reviewer` → `code_review.run_action`；
- `tester/run` → `repo_tests.run`；
- `tester/plan|run_shard|report|policy` → `release_test.run_action`；
- 参数非法返回 `{ok: false, error: "bad_params", ...}`。

## 出站接入：把 DSH 进程挂成 Hub Agent

除上文进程内 Bridge 外，也可以直接起一个 DSH 接入进程（每个任务启动独立
`dsh --profile sdk` 会话）：

```bash
multi-agent attach --hub http://127.0.0.1:8787 --id dsh-reviewer \
  --preset dsh --role reviewer:review --slots 2 --concurrency 2 \
  --dsh-profile sdk --dsh-model deepseek-flash --permission-mode workspace-write \
  --token "$MULTI_AGENT_TOKEN"
```

它在面板「接入与注册」里选 DSH 预设即可复制同样的命令；不走文本命令/stdin，
复用 `DSHSubagentRunner`。其他项目的 DSH 或不同 CLI 参数可用 `--preset custom
--command "..."` 覆盖。详见 [`ATTACH.md`](ATTACH.md)。

## 代码位置与测试

- `multi_agent/integrations/dsh_subagents.py`：Runner、Bridge、确定性 exec CLI。
- `tests/test_dsh_subagents.py`：假 DSH SDK stdio server，不调用真实模型。
- 示例：`examples/dsh_subagents/run_demo.py`。

```bash
python -m pytest tests/test_dsh_subagents.py tests/test_claude_subagents.py \
  tests/test_code_review.py -q
```
