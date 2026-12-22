# 管理面板规范（管理模式）

面板是**一个应用**，不是一堆命令的别名：起一个页面，人在这里看清「有多少 Agent、多少角色、
多少技能、多少知识库、多少模型、谁挂着谁、谁能派活」，然后认领或派活。

它守一份 profile（YAML）。profile 描述**组织关系**，`config/llm.json` 描述**端点**，
`projects/*.py` 描述**能力实现**——三件事分开，才改得动。

```
multi-agent panel --profile config/profiles/debate_stock.yaml
# [panel] A股多空辩论（投研侦探团） · mode=panel on http://127.0.0.1:8899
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
- **建角色**：写 overlay 再重载 profile，profile 不合法时回滚 overlay 那一条。

`agent.claim.enabled` 是给「空闲 Agent 自动认领」留的开关。当前版本只提供手动认领与派活，
自动认领留给调度侧（`docs/ORCHESTRATION.md`），避免面板偷偷替你派活。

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
    model: deep              # 可选，覆盖 Agent
    skills: [evidence-check]
    knowledge: [kb-macro]
    instances: 1

tasks:                       # 面板上的「一键派活」模板
  - id: daily-debate
    capability: judge
    action: verdict
    params: {topic: 今日A股}
```

校验（`ProfileError`，不静默降级）：引用必须存在（Agent / 角色 / 技能 / 知识库 / 模型档位）、
角色归属唯一、`actions` 非空。校验通过但仍需人注意的（未归属 Agent 的角色、任务模板
对不上角色、没有模型档位）进 `warnings`，面板顶部显示。

## 6. HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 页面 |
| GET | `/api/panel` | 整份清单（Agent / 角色 / 技能 / 知识库 / 模型 / 任务 / 模板 / warnings） |
| GET | `/api/overview` | 计数 + Hub 状态 + 模式表 |
| POST | `/api/claim` | `{role, agent}` 认领 |
| POST | `/api/release` | `{role}` 释放 |
| POST | `/api/dispatch` | `{role, action, params, agent}` 派活 |
| POST | `/api/roles` | `{name, agent, actions, model?, skills?, knowledge?}` 建角色 |
| POST | `/api/reload` | 重载 profile |

带 `--token` 时校验 `X-Panel-Token` / `Authorization: Bearer`。

## 7. overlay：面板改动不回写 YAML

- 位置：`<profile>.overlay.json`（可用 `--overlay` / `MULTI_AGENT_PROFILE_OVERLAY` 改）；
- 只允许四类改动：改模型档位、加角色、加 Agent、改 Agent 的模型与挂载；
- 加载顺序：YAML → overlay 覆盖 → 校验。删掉 overlay 就回到模板状态；
- 状态文件 `<profile>.panel_state.json` 存认领与任务，和 overlay 分开（可清理、可审计）。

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
- `--offline` 不探 Hub（不跑那 2.5 秒超时），运行态显示为未知；
- `</script>` 会被转义成 `<\/script>`，描述里写标签不会把页面拆断；
- 生成的文件不进仓库：它是某一时刻的存档，不是配置。

## 10. 不做什么

- 不做任务编排（那是 Coordinator 的活，见 `docs/ORCHESTRATION.md`）；
- 不代替席位执行 handler，不碰模型调用；
- 不在前端重复一遍可派活规则（页面只显示服务端给的结论与原因）；
- 不自动认领、不自动派活（开关留着，行为交给人或调度侧）。
