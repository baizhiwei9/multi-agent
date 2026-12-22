# 出站接入（multi-agent attach / binder）：Claude Code、Codex、龙虾、Hermes、DSH、自定义

多 Agent 的 Hub Agent 协议本来就是**出站**的：Agent 主动 `register → heartbeat →
长轮询 inbox 领任务 → 提交 result`，不需要公网入口，也不需要往 Hub 推任何“绑定器文件”。
所以任何本机 Agent CLI 只要在本机起一条 `multi-agent attach`，就被注册成 Hub Agent：

```bash
# 面板「接入与注册」卡片里可以直接复制（token 走环境变量，不写明文）
export MULTI_AGENT_TOKEN=...
multi-agent attach --hub http://127.0.0.1:8787 --id research-a \
  --preset claude --role analyst:brief \
  --slots 1 --concurrency 1 --token "$MULTI_AGENT_TOKEN"
```

`attach`（别名 `binder`）做的是一层薄适配：

1. 按 `--role name:act1,act2[:描述]` 注册能力、模型、槽位、标签到 Hub；
2. 领到任务后，把任务说明（或 `--input json` 的整份 JSON）通过 stdin 传给本地命令；
   若命令里写了 `{prompt}` 占位符，则替换成任务文本作为参数传入；
3. 读 stdout，按 `--output-format`（默认按 preset）整理成任务结果：
   - `json`：解析 JSON；Claude CLI 的 `{"result": "..."}` 展开为 `{"text": ...}`；
   - `jsonl`：解析事件流（Codex），取最后一条 `agent_message` / `result`；
   - `text`：整段作为 `text`；
4. 命令用 `shlex` 拆成 argv 列表执行，**不经过 shell**；命令缺失、超时、非零退出码
   都会变成明确的 `handler_error`（含退出码与 stderr 尾部），不会静默卡住。

## 内置运行时预设（`--preset`）

| preset | Agent | 默认命令 | 输入 / 输出 |
|---|---|---|---|
| `claude` | Claude Code | `claude -p --output-format json` | stdin；JSON（`result` → `text`） |
| `codex` | Codex | `codex exec --json -` | stdin；JSONL 取最后 `agent_message` |
| `openclaw`（别名 `lobster` / `龙虾`） | OpenClaw / 龙虾 | `openclaw agent --message {prompt} --json` | `{prompt}` 参数；JSON |
| `hermes` | Hermes | `hermes chat -q {prompt}` | `{prompt}` 参数；文本 |
| `dsh` | DeepSeek Harness | `dsh --profile sdk`（SDK stdio 会话） | 直接用本仓 `DSHSubagentRunner`，不经过文本命令 |
| `custom` | 其他项目 / 自研 Agent | 自己填 `--command` | stdin 传任务；可用 `{prompt}` |

说明：

- 预设只是方便复制的默认命令；如果本机 CLI 参数不同，用 `--command` 覆盖
  （或用 `--preset custom --command "..."`）；不存在的命令会在任务失败结果里明确报
  “外部命令不存在”。
- `--preset` 不影响角色能力声明：能力仍由 `--role` 决定，`--model` / `--model-kind` /
  `--models` / `--slots` / `--concurrency` 上报给 Hub 供路由与容量判断。
- DSH 预设额外支持 `--dsh-command`、`--dsh-profile`（默认 `sdk`）、`--dsh-provider`、
  `--dsh-model`、`--permission-mode`；每个任务启动独立 DSH 会话，失败返回明确错误。
- `--output-format json|jsonl|text|auto` 可覆盖预设解析；`--no-json` 等价于按纯文本返回。
- 运行日志会打印 `[attach] <id> -> <hub> preset=<preset> roles=... command=...`，
  token 不打印。

## 面板窗口

`multi-agent panel` 顶部「接入与注册」：

- 填 Hub URL（token 可选）→「接通 Hub」：URL 落盘，token 只留内存；
- 团队卡片来自 profile YAML（`config/profiles/*.yaml`；workspace 模式列出全部 app）；
- 「登记团队」记录选择，并给每个 Agent 生成所有运行时预设的 attach 命令；
- 每个 Agent 下拉可切换运行时（Claude Code / Codex / 龙虾 / Hermes / DSH / 自定义），
  选择与自定义命令通过 `POST /api/teams/preset` 落盘；自定义命令含 `--token` 明文会被拒绝；
- 面板只生成/保存命令，**不能替远端机器启动进程**；Agent 进程跑起来后在线状态才变绿。

## 移除 / 解绑 Agent

面板「在线 Agent」表（以及团队卡片里每个 Agent）都有「移除」：

1. 面板调用 Hub `POST /v1/agents/<id>/revoke`：把 Agent 从注册表摘掉并拉黑，
   它手上 `assigned` 的任务立刻记为 `failed`（错误码 `agent_removed`），不再等超时；
2. 旧 attach 进程的下一次心跳/收件箱会拿到 `403 agent_removed`，`attach` 主循环
   自动退出（**前提是远端进程还在跑**；不在线时只清 Hub/本地记录）；
3. 面板同时清掉本地保存的 `team→agent` 接入预设、自定义命令、相关 claim；
4. 同一个 `agent_id` 之后再次运行同一条 `attach` 会带 `reclaim` 注册，
   自动解除拉黑，重新上线。如果旧进程还没退出就立刻重跑同一 id，可能出现短暂重叠；
   建议确认旧 `attach` 已退出再重跑（或换一个 id）。

接口：`POST /api/agents/remove {agent_id, team_id?}`；底层 Hub 接口
`POST /v1/agents/<id>/revoke`。离线/没有 Hub 时面板只清本地接入记录。

## 代码位置与测试

- `multi_agent/external.py`：`ATTACH_PRESETS`、`CommandAgent`、`DSHCommandAgent`、输出解析；
- `multi_agent/cli.py`：`multi-agent attach` / `binder`；
- `multi_agent/panel/teams.py`：团队目录与 attach 命令生成；
- `multi_agent/panel/inventory.py` / `server.py` / `ui.py`：接入与注册窗口、`/api/teams*`、`/api/hub`；
- `tests/test_attach.py`：假命令脚本 + 假 DSH runner，不调用真实模型/CLI。

```bash
python -m pytest tests/test_attach.py -q
```
