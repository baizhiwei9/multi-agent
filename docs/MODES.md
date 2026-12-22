# 三种运行模式：插件 / 独立 / 管理面板

一句话：**同一个框架壳，三种交付形态。差别不在「能做什么」，在「谁持有会话、谁点任务、人在哪一环」。**

以前仓库里没有「模式」这个词，只有一串子命令（`serve` / `agent` / `submit` / `mcp-server`）。
用得多了会出现两种含混：

- 有人把 `mcp-server` 当「插件模式」，又希望它自己定时跑——它跑不了，配置全在宿主那边；
- 有人用 `agent` 起了一堆席位，想临时加个角色、看看谁闲着，只能改代码重启。

所以把三种形态写死成一份定义（`multi_agent/modes.py`），CLI（`multi-agent modes`）与面板
（`multi-agent panel`）共用同一份规则，不各说一套。

---

## 1. 一张表看清

| | 插件 plugin | 独立 standalone | 管理面板 panel |
|---|---|---|---|
| 谁持有会话 | 宿主（DSH / Harness / Claude Code） | 本框架 | 本框架 |
| 谁持有模型 Key | 宿主 | 本框架（`config/llm.json`） | 本框架 + 面板登记 |
| 有独立进程吗 | 没有 | 有（Hub / 席位 / Coordinator） | 有（Hub + 面板服务） |
| 任务从哪来 | 宿主在自己进程内调用 | 客户端经 MCP 调工具派活；也支持 CLI / HTTP / DAG | 人在页面上派活 / 空闲角色认领 |
| 人在哪一环 | 宿主对话里 | 不在环里，出事看日志 | 在环里，看得见清单再点 |
| 适合 | 把能力挂进别人的 Agent | 定时流水线、跨机协作 | 临时加人、看家底、认领派活 |
| 不适合 | 常驻定时、跨机编排 | 临时改角色、看谁闲着 | 纯无人值守 |

`multi-agent modes` 直接打印这张表。

---

## 2. 三个模式各自的硬边界

边界不是偏好，是**约束**——写进 `MODES[*].rules`，CLI 与面板一起执行。

### 插件模式（plugin）

- 不起后台循环、不占端口；
- 模型与 Key 由宿主给，本框架不读 `llm.json`（读了就是抢宿主的配置权）；
- 技能正文里的工具名按 `skills_loader.TOOL_MAP` 映射到 `capability.action`，
  映射不上标**不可用**，不静默失败（社区技能里 62% 的恶意样本不含代码，写在正文里）。

能力包怎么交出去见 `docs/DEV_INTERFACE.md`；Harness 封装那条线见 `docs/HARNESS_EVOLVE.md`。

### 独立模式（standalone）

> 口径（用户 2026-12-22）：**独立模式就是一个 MCP。** 你通过客户端（DuMate / Claude / 别的 MCP 宿主）
> 把任务发进来，框架做，做完把结果回给客户端。CLI 与 HTTP 是同一个进程的另外两个入口，
> 不是另一种模式。

对外入口 = `multi-agent mcp-server`（stdio MCP，把 Hub 能力暴露成 tools）。客户端看到的是
`capability/action` 工具，看不到编排；派活时必须带这两项，调度不猜。

- Hub + 席位进程常驻，角色集合启动时写死，**改角色要重启席位**；
- 任务必须带 `capability/action`，调度不猜；
- 失败按重试/降级走（`docs/ROUTING.md`），不静默吞。

这是仓库原来的默认形态，`serve` / `agent` / `coordinator` / `pipeline` 都属于它。

### 管理模式 / 面板模式（panel）

- **模型未配置的角色不可派活**：面板直接拦，不派到席位才 401；
- 同一角色同时只能被一个 Agent 占用（认领原子，`threading.Lock` 内检查+落盘）；
- 知识库可挂 Agent / 角色 / 技能三级，取并集，角色级优先；
- 一次派活 = 一轮：角色活动来自 Hub 任务历史，费用按角色与轮次从 usage 账本汇总；
- 团队派活先落到 `agents[].manager`，经理 handler 往下拆子任务；面板可点开
  `/api/task/<id>` 看同一轮的 DAG 调用图；
- 派活可带 `model_kind`，任务要求判别 / 思考模型与角色模型类型不匹配会被拒绝；
- 多个项目/公司部门用 `--workspace` 挂成园区视图（入驻公司/部门 = profile + 连接器）；
- 面板改动只写 overlay（`<profile>.overlay.json`），**不改原 YAML**——模板要发得出去。

细节见 `docs/PANEL.md`。

---

## 3. 怎么选：四个问题

1. **谁给模型付钱？** 宿主 → plugin；自己 → 后两种。
2. **任务谁点？** 宿主调用 → plugin；定时/程序 → standalone；人 → panel。
3. **要不要临时改组织结构？** 要 → panel（overlay 热改）；不要 → standalone。
4. **出事时人在不在？** 不在 → standalone 的 trace/日志；在 → panel。

一句话的经验：**先 panel 看清家底，定下来之后用 standalone 跑，需要嵌进别人就用 plugin。**

---

## 4. 代码里的对应物

| 概念 | 位置 |
|---|---|
| 模式定义与规则 | `multi_agent/modes.py`（`MODES` / `get_mode` / `render_table`） |
| 面板清单与认领 | `multi_agent/panel/{profile,inventory}.py` |
| 面板服务与页面 | `multi_agent/panel/{server,ui}.py` |
| 示例配置 | `config/profiles/*.yaml` |
| 面板规范 | `docs/PANEL.md` |

命令：

```bash
multi-agent modes                                   # 看对照表
multi-agent panel --profile config/profiles/debate_stock.yaml
multi-agent panel --profile config/profiles/balance_ai.yaml --port 8900
multi-agent panel --workspace config/panel_workspace.yaml
```
