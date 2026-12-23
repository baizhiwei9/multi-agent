# 面板规范（管理模式 / 园区视图）

面板是**一个园区面板**，不是一堆命令的别名：起一个页面，人在这里看清「有多少 Agent、多少角色、
多少技能、多少知识库、多少模型、谁挂着谁、谁能派活」，然后认领或派活。

它守一份 profile（YAML）。profile 描述**组织关系**，`config/llm.json` 描述**端点**，
`projects/*.py` 描述**能力实现**——三件事分开，才改得动。

```
multi-agent panel --profile config/profiles/debate_stock.yaml
# [panel] A股多空辩论（投研侦探团） · mode=panel on http://127.0.0.1:8899

# 多个项目/公司部门挂在同一张园区视图上
multi-agent panel --workspace config/panel_workspace.yaml
```

## 1. 角色与归属：Agent = 小组，角色 = 员工

- 一个 **Agent** 是一个小组（一个席位进程可以绑多个角色）；
- 一个**角色**是一个员工（= Hub 上的 capability），按 `actions` 接活；
- 一个角色**只能属于一个 Agent**；`roles[].agent` 与 `agents[].roles` 两边都要对得上，
  冲突直接报错，不静默择一。

面板上每个 Agent 一行，角色逐个显示 `空闲 / 已认领 / 在跑`；空闲可直接「认领」，
也可「派活」。**空闲不等于未知**：Hub 连不上时状态显示为未知，不会把同一角色派给两个人。

## 2. 模型：判别 / 思考，两级回落，空即不可派活

| 类别 | 用在哪 |
|---|---|
| `judge` 判别模型 | 打分、归并、triage、HTTP 语义核对——要快、要便宜 |
| `think` 思考模型 | 判断、论证、辩论、终裁——要能推理；`reasoning: true` 表示开思考 |

有效模型逐级回落：**角色级 `model` → Agent 级 `model` → `default_model`**。

任一级都没配上，或配上了但该档位的 `model` 字段为空，面板判 **不可派活**，把原因写在
按钮的 tooltip 里（`未绑定模型` / `模型档位 XX 未登记` / `model 字段为空`）。派活接口同样拒绝，
返回 `409` + `code=model_missing|model_unconfigured`。

这条不是洁癖：不拦的话，人点了按钮、任务派到 Hub、席位跑起来才发现没有 Key，
错误落在 handler 里，既难查又花了钱。

## 3. 技能与知识库：三级挂载，取并集

| 挂在哪 | 含义 | 优先级 |
|---|---|---|
| 角色级 `roles[].knowledge` | 这一席位专读 | 最高（排在最前） |
| Agent 级 `agents[].knowledge` | 小组内所有角色继承 | 次之 |
| 技能级 `skills[].knowledge` | 技能自带，技能换掉就一起走 | 最后 |

有效知识库 = 三者并集、去重保序。有效技能 = Agent 级 + 角色级（去重）。

知识库条目支持三种 `kind`：`dir`（本地目录，面板会判存在与否）、`library`（走
`config/libraries/*.yaml` 的库）、`db`。**存在性只对本地路径判**，库不判——库的可用性由
`library` 自己负责，面板不假装知道。

## 4. 认领与派活

```
idle ──claim──▶ claimed ──dispatch──▶ busy（Hub 上有未终结任务）
  ▲               │                     │
  └──release──────┘                     └──任务终结──▶ idle
```

- **认领**：原子（锁内「查占用 → 查模型 → 写盘」），受 `agent.claim.max_inflight` 限制；
- **释放**：幂等，没占用也返回成功；
- **派活**：先判可派活 → 再判 action 属于该角色 → 有 Hub 就提交，没 Hub 就进本地待认领队列
  （队列里带 `error`，不假装派成功）；
- **指定 Agent**：Hub 只按 `labels` 路由，不认顶层 `agent_id`；面板把目标 Agent 写进
  `labels.agent_id`（席位注册时同一个字段），所以「派给哪个 Agent」是真的生效，不只是显示；
- **按团队派活**：`agents[].manager` 指定团队负责人；「团队派活」把任务交给经理角色，
  经理自己的 handler 再用 HubClient 往下拆子任务。Hub 上的 Agent id 和 profile 团队 id
  不一致时，不拿团队 id 当硬标签，退回按 capability/action 路由；
- **模型类型校验**：派活可带 `model_kind`（`judge` / `think`）。角色绑的是判别模型时，
  `model_kind=think` 直接被 `model_kind_mismatch` 拦住；任务模板也能声明 `model_kind`；
- **空闲报告**：在线且名下角色都没有「在跑 / 已认领」的团队进入 `idle_agents`，
  页面显示它空闲、有哪些角色、用哪类模型，派活的人据此挑团队；
- **轮次**：一次派活自动带一个 `round`（可用 `params._round` 指定），
  连同 `_app` 一起交给席位记账；这些内部字段不会进 handler 的 `params`；
- **嵌套调用**：任务里再 `client.submit()` 会继承同一个 `round` / `_app`，并写
  `_parent`；这些字段由 AgentRuntime 从 handler 参数中摘掉，不进业务入参；
- **建角色**：写 overlay 再重载 profile，profile 不合法时回滚 overlay 那一条；
  写盘失败时回滚内存里的角色与 overlay；
- **容量槽位**：Agent 在线注册带 `slots`（别名 `capacity`，默认等于 runtime
  `concurrency`），Hub 报 `in_use / available_slots`，派活优先有闲槽、其次负载比例低的
  Agent；多个 `AgentRuntime` 实例或 `models` 列表都按实例/角色分别注册，**可派数量 =
  在线注册的 runtime 实例数与真实槽位之和**，不是从 profile 猜出来的；
- **角色自报**：角色可写 `want_to_do` / `can_do`（字符串列表，可自由填写），
  Hub 注册表、面板与编排规划器都能看到；**自报不授予派活动作**，真正可派仍以
  handler 注册的 `actions` 为准；
- **持久化与幂等**：认领/释放/派活/编排落盘采用临时文件原子替换；写盘失败会回滚内存
  改动并返回 `state_persist_failed`；同一 `idempotency_key` 重放返回已有任务/编排，
  不再重复派发。

### 4.1 无模板编排：拆 → 按波派 → 统一归并

页面「无模板编排」区块或 `POST /api/orchestrate`：

- 传了 `template_id`：仍走原逻辑，直接派给模板指定角色，不拆单；
- 没传模板：把 profile 角色 + Hub 在线 Agent 合成能力目录（含模型、槽位、自报），
  用 `planner` 模型拆成 DAG，交给 `plan_graph.validate` 校验（节点、判定/反证、
  可复现窗口、未知能力/动作、依赖无环）；不合法会把校验错误回喂规划器重试一次，
  仍不合法返回 `plan_invalid`；规划模型不可用则明确降级为单节点计划
  （`source=fallback_single_node`）；
- 按 DAG 波次派活（同波同 `_round`，带 `_orchestrate` / `_node` 内部字段和每节点
  幂等键 `orch-xxx:<node>`），前波成功才跑后继；失败/跳过如实记在节点上；
- 全部收口后由归并模型统一输出；归并模型失败时输出确定性的分节点摘要，
  `merge.source=fallback` 并带降级原因；
- Hub 离线时计划仍会生成并保存为 `state=planned`（`note` 写明尚未派发）；
- 编排记录随面板状态文件持久化（最近 50 条），可用 `/api/orchestration/<id>` 查回。

`agent.claim.enabled` 是给「空闲 Agent 自动认领」留的开关。当前版本只提供手动认领与派活，
自动认领留给调度侧（`docs/ORCHESTRATION.md`），避免面板偷偷替你派活。

### 4.2 任务库：没空闲就入库，按并发排队执行

面板模式自带一个**持久化任务库**（SQLite / MySQL），不需要开关。派活不再要求
「此刻有空闲 Agent」：提示词、图片处理等任务先进库排队，后台 worker 按并发上限
把它们提交给 Hub；Hub 没空、暂时连不上时任务留在库里，不丢、不重复提交。

- 状态：`queued`（排队）/ `running`（已提交 Hub，执行中）/ `succeeded` /
  `failed` / `canceled`；`attempts` 记录尝试次数；
- 面板「任务库」区块始终显示：有几个执行中、几个未完成、每条任务的状态 /
  Hub 任务号 / 错误；
- 面板「派活」与 `POST /api/dispatch` 在任务库启用时**默认先入库**；要沿用原来的
  同步提交，显式传 `queue: false`；
- 后台 worker 每 `poll_interval` 秒对账一次，并最多让
  `concurrency`（默认 10）条任务处于在途 `running`；实际的并发执行数仍受 Hub
  在线 Agent 的槽位限制——任务库只是不再让人工等空闲；
- 每天 `nightly`（本地时间 `HH:MM`，默认 `03:00`）巡检一次：`running` 超过
  `stale_timeout` 的重新排队（达到 `max_attempts` 则判失败）；`failed` 且未到
  重试上限的重新排队；排队的任务继续按并发提交；
- Hub 提交失败 / 网络错误按 `retry_backoff` 秒退避重试，不静默吞；
- 也可显式入队：`POST /api/task-queue/enqueue`（单条或 `tasks: [...]` 批量）；
  排队中的任务可取消，失败 / 已取消的可手动重试。

```yaml
task_queue:
  backend: sqlite            # sqlite | mysql
  path: task_queue.db        # sqlite：相对 profile 所在目录
  concurrency: 10            # 同时在途上限；可按机器调到 20 等
  poll_interval: 2           # worker 轮询间隔（秒）
  nightly: "03:00"           # 每晚巡检时间；留空表示关闭
  max_attempts: 3
  stale_timeout: 3600        # running 多久算卡住
  retry_backoff: 30
  task_timeout: 3600         # 提交给 Hub 的任务超时（秒）
  retention_days: 30         # 已完成/失败/取消的任务历史至少保留天数（0=永久）
  ui_upload_dir: ""          # UI 任务附件与 quickAssign 上传目录；空=<state 文件名>.panel_uploads（按 profile 隔离）
  # ui_upload_roots: [uploads]  # 可选；覆盖可读根目录（相对 profile 目录）；[] = 全禁
  allow_wait_js: false       # 默认禁用页面 wait.js；需要才显式开
  # backend: mysql 时：
  # host: 127.0.0.1
  # port: 3306
  # user: user
  # password_env: MYSQL_PASSWORD   # 建议从环境变量读；password 也可但不建议明文
  # database: multi_agent
  # table: ma_task_queue
```

MySQL 后端需要额外安装 `PyMySQL`（`pip install PyMySQL`），SQLite 零依赖。接口与
页面快照只回 `password_set`，不回密码；任务库的 `path` 为空时默认是 state 文件旁边
的 `<state 文件名>.task_queue.db`，不同 profile / state 不共库。

### 4.3 输入窗口任务：按 DOM id 把内容塞进面板页，再执行下一步

任务库不只能派给 Hub Agent，也可以跑**面板页上的输入窗口**。一条 UI 任务把多个窗口
（提示词、图片/文件、下拉、勾选）压在一个 JSON 里，key 是面板页的 DOM 元素 id；
**由当前打开的面板页自己**从任务库认领任务，按 id 填好后触发下一步（不需要后端浏览器）：

```json
{
  "windows": {
    "quickGoal": {"type": "text", "value": "分析今日半导体板块资金面"},
    "quickImages": {"type": "image", "files": [{"name": "chart.png", "base64": "..."}]},
    "dRole": {"type": "select", "value": "M1"}
  },
  "next": {"action": "click", "id": "quickAssignBtn"},
  "wait": {"selector": "#lastSubmit a", "timeout": 30}
}
```

- 窗口类型：`text`/`textarea`/`number`/`password`/`search`、`select`、`checkbox`、
  `file`/`image`；不写 `type` 时页面按元素自动判断。图片/文件在入库时读成 base64
  写进任务 JSON（接口可用 `path`/`paths`/`base64`/`data`，也接受 `data:image/...`），
  页面用 `DataTransfer` 塞进 `input[type=file]`。
- 服务端按路径读附件时只允许 `ui_upload_dir`（默认 `<state 目录>/<state 文件名>.panel_uploads`，同一 state 目录下不同 profile 互不共享）
  或显式 `ui_upload_roots`（相对 profile 目录；空列表表示全禁）；profile/state
  目录里的其他文件（例如 token、配置里的密钥）不会被这条读取通道碰到。
- `next`：`{"action": "click", "id": "按钮 DOM id"}` 或 `"按钮 id"`；`wait` 可选，
  默认支持声明式等待：`selector` + `text`/`visible`/`value`/`attr`（`attr` 配合 `attrName`），
  或不带 selector 的页面文本 `text`；`wait.js` 默认禁用，仅当 profile 显式
  `task_queue.allow_wait_js: true` 才允许执行。`capture` 可按 id 抓回结果文本。
- 可选 `"app": "<公司/部门 id>"` 只让对应 `?app=` 的面板页认领。
- 面板页每 2 秒轮询 `GET /api/task-queue?status=queued&kind=ui`（列表接口会剥掉内联
  base64/大附件，只用于筛窗口 id），只认领本页真的有这些窗口 id 的任务；
  `POST /api/task-queue/ui/claim` 原子置 running 并带租约，认领后页面用
  `GET /api/task-queue/task?id=<id>` 取完整任务，执行期间定时
  `POST /api/task-queue/ui/heartbeat` 续租，`POST /api/task-queue/ui/complete`
  带 `client` 条件回报 succeeded/failed。多个标签页不会抢同一条。
- 面板页「任务库」里提供 JSON 输入框可手工入库；`POST /api/task-queue/ui` 同样接受
  上面的对象。页面「安排工作」新增 `quickImages` 多文件输入，`quickAssign()` 会把
  图片内容随任务一起送走（保存到 `ui_upload_dir`，默认 `<state_dir>/<state 文件名>.panel_uploads/`，并按 profile 隔离；可显式配置 `ui_upload_dir`，路径放进任务
  `params.attachments`）。
- UI 任务不需要 Hub 在线；它由页面执行，后端只保存和调度状态。执行结果
  （填充了哪些窗口、时间）落在任务 `result`，失败原因落在 `error`；页面关闭期间任务
  留在 queued，下次打开同一页面自动继续。

**历史保留**：`retention_days` 默认 30 天（0 表示永久）。夜间巡检清理的只会是超过
保留期的 `succeeded`/`failed`/`canceled` 任务；`queued`/`running` 永远不会因为保留
期被删。每条任务保存完整 `params`、`result`、`error`，可用
`GET /api/task-queue?status=failed&limit=500` 回看当时内容。

## 5. profile 字段表

```yaml
profile: debate_stock        # 必填，面板标题用
title: A股多空辩论
mode: panel                  # panel | standalone | plugin（面板只认 panel）
kind: research               # 自定义标签：research / game / ops…
description: 一句话说明

hub:                         # 可选；不填则只看组织关系，不连运行态
  url: http://127.0.0.1:8787
  token_env: MULTI_AGENT_TOKEN

models:                      # 必填（可为空映射，但角色会全判不可派活）
  <key>:
    kind: judge | think
    model: <模型名>           # 空 = 未配置
    provider: siliconflow
    reasoning: false          # 是否开思考
    url/token_env/note: ...

default_model: deep          # 可选，最后一级回落

skills:                      # 可选
  - name: news-triage
    kind: builtin | local | external
    path: skills/xxx          # kind=local 时给
    tools: [shell.run]
    knowledge: [kb-news]      # 技能自带知识库

knowledge:                   # 可选
  - name: kb-macro
    kind: dir | library | db
    path: kb/宏观             # kind=dir/db
    config: config/libraries/datahub.yaml   # kind=library
    description: ...

agents:                      # 一个小组一条
  - id: research-a
    title: 研究员组 A
    model: deep
    manager: analyst_macro   # 可选；团队派活先交给它（必须在自己的 roles 里）
    roles: [analyst_macro]
    skills: [news-triage]
    knowledge: [kb-news]
    claim: {enabled: true, capabilities: [], max_inflight: 2}
    endpoint: ""             # 可选，展示用

roles:                       # 一个员工一条
  - name: analyst_macro
    title: 宏观分析师
    agent: research-a
    actions: [argue]         # 必填，Hub 按 capability/action 派活
    want_to_do: [写日报]     # 可选，角色自报想做什么（不扩权）
    can_do: [拆因子, 画图]   # 可选，角色自报能做什么（不扩权）
    model: deep              # 可选，覆盖 Agent
    skills: [evidence-check]
    knowledge: [kb-macro]
    instances: 1

tasks:                       # 面板上的「一键派活」模板
  - id: daily-debate
    capability: debate
    action: run
    agent: research-a        # 可选；限制模板属于哪个团队
    model_kind: judge        # 可选；派活前校验模型类型
    params: {topic: 今日A股}

task_queue:                  # 可选；不配就用默认 SQLite（见 4.2）
  backend: sqlite            # sqlite | mysql
  path: task_queue.db
  concurrency: 10
  nightly: "03:00"
  retention_days: 30
  # UI 任务附件默认只允许读 <state 文件名>.panel_uploads（按 profile 隔离）；下面可改目录/白名单
  # ui_upload_dir: uploads
  # ui_upload_roots: [uploads]   # 显式给则只认这些（相对 profile 目录）；[] = 全禁
  # 页面 wait.js（在面板页里 eval 任务 JSON 的字符串）默认禁用，要开才写 true
  allow_wait_js: false
```

校验（`ProfileError`，不静默降级）：引用必须存在（Agent / 角色 / 技能 / 知识库 / 模型档位）、
角色归属唯一、`actions` 非空。校验通过但仍需人注意的（未归属 Agent 的角色、任务模板
对不上角色、没有模型档位）进 `warnings`，面板顶部显示。

## 6. HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 页面（园区视图为空壳；`?app=<id>` 看某个公司/部门） |
| GET | `/api/panel` | 整份清单（Agent / 角色 / 技能 / 知识库 / 模型 / 任务 / 模板 / warnings / 能力目录 / 编排记录 / 状态落盘） |
| GET | `/api/catalog` | 当前可派能力目录（profile + Hub 在线合并，含模型/槽位/自报） |
| GET | `/api/orchestrations` | 最近的无模板编排记录 |
| GET | `/api/orchestration/<id>` | 单条编排详情（节点/结果/归并） |
| GET | `/api/overview` | 计数 + Hub 状态 + 模式表 |
| GET | `/api/teams` | 可接入团队模板目录（profile YAML + 在线状态 + 各运行时 attach 命令） |
| GET | `/api/workspace` | 园区视图：所有入驻公司/部门 + 聚合计数 |
| GET | `/server-develop` | Server Develop 页面（园区管理台入口） |
| GET | `/api/server-develop/runs?limit=30` | Server Develop 运行记录摘要 |
| GET | `/api/server-develop/run/<id>` | 单次 Server Develop 的轮次/评审/测试/发布详情 |
| GET | `/api/server-develop/download/<id>` | 下载通过后的发布压缩包（zip） |
| GET | `/api/task/<id>` | 一条派活（轮次）的 DAG：节点 / 父子边 / 本轮费用 |
| GET | `/api/task-queue?status=&kind=&limit=` | 任务库状态：并发 / 夜间巡检 / 保留天数 / 各状态计数 / 任务摘要（剥掉内联大附件，可按状态/类型回看历史） |
| GET | `/api/task-queue/task?id=` | 单条任务详情（含完整 params/附件），页面认领后读取 |
| POST | `/api/claim` | `{role, agent}` 认领 |
| POST | `/api/release` | `{role}` 释放 |
| POST | `/api/dispatch` | `{role, action, params, agent, model_kind?, idempotency_key?, queue?}` 派活；任务库启用时默认先入库 |
| POST | `/api/task-queue/enqueue` | 显式入任务库：单条 `{role, action, params?, agent?, model_kind?, idempotency_key?}` 或 `{tasks: [...]}` 批量 |
| POST | `/api/task-queue/ui` | 输入窗口任务：`{windows: {DOM id: 文本或 {type,value/path/base64}}, next, wait?, capture?}` |
| POST | `/api/task-queue/ui/claim` | 页面认领一条 queued UI 任务：`{id, client?}` |
| POST | `/api/task-queue/ui/heartbeat` | 页面续租运行中的 UI 任务：`{id, client}` |
| POST | `/api/task-queue/ui/complete` | 页面回报结果：`{id, ok, result?, error?, client?}`（按租约 owner 条件更新） |
| POST | `/api/task-queue/cancel` | `{id}` 取消排队中的任务 |
| POST | `/api/task-queue/retry` | `{id}` 失败 / 已取消的任务重新排队 |
| POST | `/api/task-queue/sweep` | 立即执行一次夜间巡检（手工排查 / 运维用） |
| POST | `/api/orchestrate` | `{goal, template_id?, params?, wait?, planner?, timeout_s?, idempotency_key?}` 有模板直派 / 无模板拆派归并 |
| POST | `/api/roles` | `{name, agent, actions, model?, skills?, knowledge?, want_to_do?, can_do?}` 建角色 |
| POST | `/api/reload` | 重载 profile |
| POST | `/api/hub` | `{url, token?}` 设置 Hub URL（token 只留内存，不落盘不回显）并探测 |
| POST | `/api/teams/register` | `{team_id}` 登记团队模板（只记录选择，不代为启动进程） |
| POST | `/api/teams/preset` | `{team_id, agent_id, preset, command?}` 保存该 Agent 的接入运行时或自定义命令 |
| POST | `/api/server-develop/start` | `{requirement, repo_root?, max_rounds?, demo?, accept_missing?}` 启动 Server Develop |
| POST | `/api/server-develop/preflight` | `{requirement, repo_root?}` 前置检查：按需求/仓库推断外部工具并检查是否安装 |
| POST | `/api/server-develop/install` | `{tool_ids, requirement, repo_root?}` 安装检查清单里可自动安装的缺失 Python 包 |

面板默认**强制鉴权**：`--token` / `MULTI_AGENT_PANEL_TOKEN` 都没给时，启动会生成一个 token
写到 `<profile>.panel_token`（0600，可用 `MULTI_AGENT_PANEL_TOKEN_FILE` 改位置），并在启动日志
打印带 token 的地址；请求校验 `X-Panel-Token` / `Authorization: Bearer`，浏览器也可用 `?token=…`。
仅本机调试需要无鉴权时用 `--no-token`（或 `MULTI_AGENT_PANEL_NO_TOKEN=1`），面板会在
stderr 明确警告并打印绑定地址；非回环地址上默认拒绝无 token 启动（除非显式设置
`MULTI_AGENT_PANEL_ALLOW_INSECURE_BIND=1`）。

跨域默认不放行：只有同源（`Origin` 与 `Host` 一致）或 `MULTI_AGENT_PANEL_CORS` 列出的来源才回
`Access-Control-Allow-*`；不再无条件发 `Access-Control-Allow-Origin: *`。

## 7. overlay：面板改动不回写 YAML

- 位置：`<profile>.overlay.json`（可用 `--overlay` / `MULTI_AGENT_PROFILE_OVERLAY` 改）；
- 只允许四类改动：改模型档位、加角色、加 Agent、改 Agent 的模型与挂载；
- 加载顺序：YAML → overlay 覆盖 → 校验。删掉 overlay 就回到模板状态；
- 状态文件 `<profile>.panel_state.json` 存认领、任务、Hub URL、已登记团队和 Agent 接入预设/自定义命令，
  和 overlay 分开（可清理、可审计）；**Hub token 只留进程内存，不写入状态文件、不回显**。

## 8. 示例配置

| 文件 | 对应项目 | 形态 |
|---|---|---|
| `config/profiles/debate_stock.yaml` | `examples/detective_panel` | 研究员分头看 → 经理汇总 → 对辩 → 审计复核 |
| `config/profiles/balance_ai.yaml` | `multi_agent/projects/trade/futures_balance.py` | 取数建表 → 期次/库存判定 → 终审 → 报告 |
| `config/profiles/meeting.yaml` | 应用仓 `MeetingAnaly` | 编排 → 取数 → 抽取 → 审计 → 辩证 → 出图 |

三份都能被 `load_profile()` 校验通过；`balance_ai` 故意留了一个未填模型名的 `judge` 档，
`meeting` 的 `rule` 档也是空的，用来演示「模型空 = 不可派活」在面板上长什么样。

## 9. 静态快照（没有端口也能看）

服务跑在沙箱 / 内网、外面连不上时，把页面导成单文件：

```bash
multi-agent panel --profile config/profiles/debate_stock.yaml \
    --snapshot panel.html [--offline]
```

- **同一份模板**：复用服务端的 `PANEL_HTML`，不维护两套页面；
- **数据内联**：清单写进 `window.__PANEL__`，打开即有数，不需要服务；
- **只读**：`fetch` 被换成桩，认领/派活/建角色在这个文件里只提示「这是静态快照」，不改状态；
- `--offline` 不探 Hub（不跑那 2.5 秒超时），运行态明确显示「离线 / 未知」，
  不会被误读成「Hub 没配」；
- `</script>` 会被转义成 `<\/script>`，描述里写标签不会把页面拆断；
- 生成的文件不进仓库：它是某一时刻的存档，不是配置。

## 10. 园区视图：一个园区面板托管多个入驻公司/部门

面板就是园区；每个项目/AK 应用是入驻园区的公司/部门：

```yaml
# config/panel_workspace.yaml
workspace: park
title: 园区管理台
apps:
  - id: debate_stock
    title: 股票投研部门
    profile: config/profiles/debate_stock.yaml
    connector: hub
  - id: balance_ai
    profile: config/profiles/balance_ai.yaml
    connector: hub
```

```bash
multi-agent panel --workspace config/panel_workspace.yaml
multi-agent panel --workspace config/panel_workspace.yaml \
    --snapshot company.html --offline
```

### 10.1 公司/部门 = profile + 连接器（不是给项目写子类）

- **不选子类**：`examples/detective_panel`、`projects/trade/futures_balance.py` 继续是独立项目，
  不继承面板、不反向依赖 UI，换项目不用改类继承链；
- **不选项目内嵌**：面板只是读方；把 UI 塞进项目会让每个项目都背一份管理页面；
- **选公司/部门条目 + 连接器**：workspace 里一行就是一个入驻公司/部门，项目能力仍由它自己的 profile 描述；
  连接器只回答「去哪里看这个公司/部门的角色活动与费用」。当前通用连接器是 `hub`：
  读该部门 profile 的 Hub 任务历史和 usage 账本。以后要接项目专有数据，
  在连接器层加，不动项目代码，也不用复制页面。

### 10.2 角色活动：这一轮每个角色做了什么

- Hub 任务历史按 `capability` 映射回 profile 里的角色；页面「角色活动」列出
  时间 / 角色 / 动作 / Agent / 状态 / 结果摘要 / 轮次；
- 每个角色卡片也带自己的最近活动，不把「空闲」误当成「什么都没做过」；
- 结果摘要只取 `text/summary/decision/...` 的前 180 字，不把整份报告塞进列表。

### 10.3 这一轮费用：按角色与轮次汇总

- AgentRuntime 处理任务时把 `task_id / agent_id / capability / action / round / app`
  写进 `usage_context`；`llm.chat` 每次调用把上下文一起落到跨进程 usage 账本
  （`$MULTI_AGENT_USAGE_DIR/usage-YYYY-MM-DD.jsonl`，默认 `~/.cache/multi-agent/usage`）；
- 面板按 `capability` 与轮次聚合，复用 `UsageLedger` 的单价口径，给出：
  最近一轮费用、窗口合计、按角色分项、按轮次列表；未回 usage 的调用只计次数，
  未定价模型按 0 计并标出来；
- 没有上下文的历史调用不会硬塞进某个角色/轮次：能按角色名/任务匹配的才归入这个公司/部门，
  否则不归入，避免不同公司/部门重复计费。

### 10.4 公司/部门入驻 / 园区 Agent 资源 / 公共任务入口

面板就是园区；AK 应用是入驻园区的公司/部门，角色是使用园区 Agent 资源的员工：

- **公司/部门 profile**：无固定 Agent，只声明角色/动作/模型类型；用
  `POST /api/workspace/companies/register`（字段 `id/title/roles/hub_url`）登记，
  profile 落到 workspace 的 `companies/` 目录；同 id 登记时带 `replace` 可覆盖静态配置；
- **园区 Agent 资源**：Agent 是园区提供的公共机器；角色（员工）带自己公司/部门的知识库，
  不同公司/部门的角色与知识库不能混在一台 Agent 上。同一台 Agent 同一时刻只服务一个
  公司/部门；系统默认按公司角色清单绑定全部角色，手动绑定/解绑后续补；绑定角色全部释放后
  Agent 回空闲池，才能租给下一个公司/部门；
- **Agent 资源租约（v1）**：`shared.companies resource` 启动只带 `park/resource`
  控制角色的空闲资源；公司页「申请空闲 Agent 资源」调用
  `POST /api/workspace/resources/lease {company_id}`，系统绑定该公司全部角色；
  资源占用为 0 后，面板「释放」调用 `POST /api/workspace/resources/release {agent_id}`
  解绑公司角色并回池；仍有员工占用时拒绝回池；
- **公司/部门内任务入口**：`?app=<company_id>` 页面里按角色派活或无模板编排；能力目录在
  角色没有固定 `agent` 时从园区资源里聚合支持该角色的 Agent 槽位；公司/部门专属页面
  只看到本公司/部门的角色，不吸收其他公司的在线角色，跨公司任务走公共入口；
- **公共任务入口**：`POST /api/workspace/orchestrate {goal}` 先用 `planner` 强思考模型
  从入驻公司/部门目录里选公司/部门，再交给它按角色拆单/编排；模型不可用时只在目标能
  匹配公司/部门/角色关键词时降级，否则明确返回 `route_unavailable`；
- `companies/` 里的动态公司/部门在重启后继续生效，并覆盖同 id 的静态 workspace 配置。
- 反向代理挂载：启动面板时设 `MULTI_AGENT_PANEL_BASE=/前缀`，首页链接与 API 自动带前缀，
  服务端同时接受带/不带前缀的路径；AK 的 DSH 插件把本机面板挂到 `/akpark`，复用 DSH
  已暴露的私有 IP/端口（`https://<host>:8443/akpark/?token=...`），不需要额外 Docker 端口映射。
- 页面可读性：公司/部门 profile 没有固定 Agent 属正常（角色由园区资源池租用），不再提示
  “角色未归属任何 Agent”；安排工作/派活返回的编排/任务 ID 可点开看当前节点或 DAG；
  “保存模板并生成 attach 命令”只用于旧版有固定 Agent 的团队模板，不会拉起 Agent。
  页面最前面有“正在执行”区域，列出未终态的编排和 Hub 任务并每 15 秒刷新。

### 10.5 Server Develop：输入需求 → 开发 → 代码评审 + 测试 → 打回 → 发布

园区管理台新增 **Server Develop** 页（左侧/顶部导航进入，路径 `/server-develop`）。页面
输入开发需求后启动一条按轮次循环的流程：

```
需求 ─► DSH 开发经理 Supervisor（隔离副本）
          │  评估复杂度 → 1..10 个开发子 Agent
          ├── subagent × N（DSH 原生、文件范围不重叠）─► Supervisor 汇总
          │
          └──► code-review ─► test-gate（评审/测试发现回传同一 Supervisor 会话）
                                  │ 全部通过
                                  ▼
             release/（patch + 报告 + manifest + zip + DAG 调用图）
```

- **多 Agent 开发**：`DSHDeveloper` 绑定同一个 DSH Supervisor 会话跨轮续聊。Supervisor
  先评估复杂度，按简单/中等/复杂/非常复杂决定 1 / 2–3 / 4–6 / 7–10 个开发子 Agent，
  通过 DSH 原生 **`subagent` 工具**并行派工；子 Agent 的文件/模块范围必须互不重叠，
  完成后由 Supervisor 汇总。若 Supervisor 忘了调用 `subagent`，系统会纠一次；仍没有
  子 Agent 时该轮直接失败（不会伪装成多 Agent 开发）；
  `workspace.server_develop` 可配 `enabled`、`repo_root`、`demo_ticket`、`work_root`、
  `max_rounds`、`stage`、`provider/model`、`permission_mode`、`timeout_s`；
- **隔离**：源仓库先复制到 `<work_root>/<run_id>/repo` 并建 git 基线，开发/评审/测试都
  不动源仓库；`work_root` 默认是 workspace 文件同级的 `server-develop/`；
- **前置检查**：启动前按需求关键词与仓库清单推断所需外部工具（基础：git / python /
  pytest / dsh；需求提到 exe/Windows → PyInstaller；Android/APK → JDK / Gradle /
  Android SDK；还识别 Node、Go、Rust、.NET、CMake、Docker 等项目），逐项检查是否
  已安装并给出原因和安装提示。缺失时 `POST /api/server-develop/start` 返回
  `409 code=preflight_missing`，页面展示清单并给用户选择：安装可自动安装的项
  （pytest / PyInstaller 通过当前 Python 的 `pip install --user`），或明确点
  “仍然开始”（`accept_missing=true`，只交付源码 zip）。**必需工具**（git / python /
  pytest / dsh；demo 不需要 dsh）缺失时不能跳过；构建/打包类工具（PyInstaller、
  JDK、Gradle、Android SDK 等）可以明确跳过。系统级工具只给可复制的安装提示，
  不替用户改宿主机；页面也可手动“检查环境”；
- **评审与测试**：直接复用 `code_review.review` 与 `release_test.plan/run_shards/report`
  （与 `code-review` / `test-gate` 技能同一套确定性实现）；只有 review verdict=`pass`
  且 release 阶段 test verdict=`pass` 才继续，`suspect`/`fail`/测试失败/没有可用测试
  都会把发现回传给同一 harness 会话继续修；
- **展示与发布**：页面显示每轮开发总结、改动文件、评审 findings、测试报告和回传意见；
  达到轮次上限仍未通过会标记 `failed` 且不生成发布包；通过后生成
  `release/patch.diff`、`release_report.md`、`manifest.json` 及最后一轮评审/测试证据，
  并打成 `server-develop-<run_id>.zip`：`app/` 是开发后的完整仓库，根目录放补丁、
  报告、测试证据、DAG 调用图、manifest 与 `SERVER_DEVELOP_USAGE.md`。页面有“下载压缩包”按钮，
  对应 `GET /api/server-develop/download/<run_id>`。发布包可直接下载解压使用；
  它不会自动部署线上，也不会凭空生成 exe/APK（需要目标项目自己的构建工具链接入）；
- **DAG 调用图**：每个子 Agent 来自真实的 DSH `subagent.started/finished` 通知，
  不是事后手画；图节点包括用户需求、Supervisor 拆单/汇总、开发子 Agent、
  code-review、test-gate、门禁（通过/打回）、下一轮 Supervisor 和发布包。
  页面内联 SVG 展示，同时写 `call_graph.json` / `call_graph.md`，并用现有
  `observability.pipeline_map` 画 `pipeline_map.png`（Pillow 可用时）；
  每个节点的状态与子 Agent 数量都来自本轮真实结果；
- **示例**：`examples/server_develop/` 有最小服务端仓库、测试和示例补丁；
  页面「跑示例（离线补丁）」或 `python examples/server_develop/run_demo.py` 可离线走完
  同一条链路，真实调用评审与测试；`run_demo.py --dsh` 则交给真实 DSH Supervisor
  拆子 Agent 开发（需要本机 dsh + 模型）。
- **接口**：`POST /api/server-develop/start` 异步启动；`GET /api/server-develop/runs`
  与 `/api/server-develop/run/<id>` 供页面轮询；`GET /server-develop` 返回页面。
  `server_develop: false` 可整体关闭该页与导航入口。

## 11. 团队派活与 DAG 调用图

派活有两种入口：

- **按角色**：选角色 + 动作 + 模型要求；目标团队不在线、但同 capability/action 有别的在线席位时，
  按 capability 路由；在线但没有任何席位支持时直接拒绝 `agent_offline`，不丢进队列等失败。
- **按团队**：选有 `manager` 的 Agent，页面列出该经理角色匹配的任务模板；
  派给经理后，经理的 handler 往下拆子任务。debate_stock 里经理是 **Supervisor**
  （`supervisor/run`，内部复用评议引擎），它把一轮拆成 4 个分析师的 `brief` +
  Supervisor 的 `verdict`，子任务会出现在同一 `round` 里。

子任务图：

- `HubClient.submit` 自动给子任务写 `_parent` / `_round` / `_app`，
  Hub 任务表里因此有完整的父子关系；
- 面板任务表 / 角色活动表里的「DAG」按钮，打开 `/api/task/<id>`：
  节点 = 一条 Hub 任务（角色/动作/状态/耗时），边 = 父任务 → 子任务；
  根任务标「根」，节点颜色对应成功 / 失败 / 运行中；同一轮的模型费用一并显示；
- 没有 Hub 任务的纯本地面板派活，也能点开，显示单节点（不会假装有子任务）。

## 12. 接入与注册（面板窗口 + 多运行时 attach）

页面顶部「接入与注册」是填 Hub 地址和注册团队/Agent 的窗口：

园区首页顶部的「登记入口」现在分成两种：

- **部门登记（整队 / 本机 Agent 资源）**：粘贴包含 `id`、`title`、`roles`（全部角色）
  的部门清单，登记后自动从本机空闲 `resource-*` 资源池申请一台并绑定整个团队；
  没有空闲资源时部门仍登记成功，但会明确提示资源申请失败；
- **远程 Agent 登记**：远程 Agent 不能从面板直接拉起，必须填唯一的 Agent 名字/ID 和
  **资源类型 / 运行时**（当前本机 `agent-*`/`resource-*` 是 AK Python + DeepSeek，不是
  DSH 子 Agent，也不是 Claude/Codex）。AK Python 资源用 `shared.companies resource`
  （空闲资源）或 `serve --company <id>`（直接服务部门）；DSH/Claude Code/Codex/OpenClaw/
  Hermes 用 `multi-agent attach --preset … --role …` 按固定角色远程接入，需要远程机有对应
  CLI。命令只在远程机器能访问 Hub 时可用，页面会提示 Hub 地址是否为 `127.0.0.1` 本机
  回环。Hub token 走环境变量 `MULTI_AGENT_TOKEN`，不写入页面。

- **Hub URL / Token**：填 `http://…` 或 `https://…`，点「接通 Hub」保存并探测。
  URL 写进 `<profile>.panel_state.json`；token 只留进程内存，重启后从
  `MULTI_AGENT_TOKEN`（或 profile 的 `hub.token_env`）读取，不回显、不落盘；
- **团队模板**：自动列出同目录 / 当前 workspace 的 `config/profiles/*.yaml`
  （如 `debate_stock`、`meeting`），卡片显示角色、任务模板、模型档、Agent 列表和在线数；
  点「登记团队」记录选择（落盘 `registered_teams`），页面明确提示**登记不等于在线**；
- **每个 Agent 的运行时**：下拉选择 Claude Code / Codex / OpenClaw（龙虾）/ Hermes /
  DSH（DeepSeek Harness）/ 自定义命令，页面即时切换对应的 `multi-agent attach …` 命令，
  可复制到对应机器运行；选择与自定义命令落盘（`agent_presets` / `agent_commands`）；
- **出站绑定器，不推绑定器文件**：不需要远端向 Hub 发绑定器或配置公网入口。
  在 Agent 所在机器跑 `multi-agent attach --hub <URL> --id <agent_id> --preset <runtime> ...`，
  它会出站 `register → heartbeat → 长轮询 inbox → result`；任务说明/JSON 走 stdin
  （命令含 `{prompt}` 时替换成参数），stdout 按 JSON / JSONL / 文本整理回传。
  命令末尾引用 `--token "$MULTI_AGENT_TOKEN"`，不写明文 token；
- **自定义命令**：其他项目的 Agent（包括其他 DSH 部署、自研脚本）选「自定义命令」，
  填可执行命令即可（`--token` 不允许写进命令文本）。DSH 预设直接走本仓
  `DSHSubagentRunner` 的 `dsh --profile sdk` 会话，不经过 shell。

各运行时细节见 [`ATTACH.md`](ATTACH.md)。

## 13. 不做什么

- 不做常驻流程调度（预定义流水线归 Coordinator，见 `docs/ORCHESTRATION.md`）；
  面板只做即时的一次性无模板编排（拆→派→归并），不替代 Coordinator；
- 不代替席位执行 handler，不碰模型调用；
- 不在前端重复一遍可派活规则（页面只显示服务端给的结论与原因）；
- 不自动认领、不自动派活（开关留着，行为交给人或调度侧）。
