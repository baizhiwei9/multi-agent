# 一句话跑一局（贴进 DSH 的提示词模板）

把下面这段整体贴给 DeepSeek Harness，把 `{{议题}}` 换成你要问的一句话即可。
Harness 会自己起 Hub、给每个 sub agent 起一个 MCP server（协调者模式），
让它们领角色、轮流发言，最后按圆桌记录拼报告。

---

```
任务：就「{{议题}}」组织一场多席圆桌讨论。你负责编排，观点由各 sub agent 自己说。

一、起服务（后台常驻，一次就够）
  1. 起 Hub + worker：
     LLM_TOKEN=<你的key> bash examples/detective_panel/start_panel.sh
     记下它打印的 Hub 地址（默认 http://127.0.0.1:8787）与 token。
  2. 确认角色在注册表里：python -m multi_agent.cli agents --hub <地址> --token <token>

二、给每个 sub agent 起一个 MCP server（协调者模式）
  每个 sub agent 一条命令，角色池按「发言顺序」写：
  python -m multi_agent.cli mcp-server --hub <地址> --token <token> \
    --coordinator --name agent-1 \
    --role analyst_macro --role bull_policy --role bear_valuation \
    --role supervisor --role challenger
  多个 sub agent 共享同一个 PANEL_CLAIM_DB（默认 ~/.cache/multi-agent/panel_coordinator.db），
  这样谁领了哪个角色是全局唯一的，不会两个人抢同一席。

三、每个 sub agent 的动作（按顺序，一轮一次；要做多轮就重复 3 次）
  1. panel__roster  —— 看角色清单、谁被领了（只为掌握局面，不要凭它发言）
  2. panel__claim   —— 不传 capability，由协调者分配一个空闲角色；回包里记下 capability
  3. panel__read    —— topic={{议题}}，拿到前面已发言的全部内容（since 用上次的 next_since）
  4. panel__speak   —— topic={{议题}}，把上一步读到的前文原文作为 transcript 传进去；
                       其余证据参数（evidence/market/calendar）如果有就一起透传
  5. panel__state   —— 看还差谁没发言；如果还有 pending，等那个 sub agent 说完再继续

四、收尾
  最后一个 sub agent 发言后，用 panel__read 读全桌，按这个结构写 Markdown 报告：
  ## 结论（先看这个）   方向/仓位、风控、技术面位置、证据充分性
  ## 证据充分性         每个席位：可核对事实条数（字段=数值+单位/日期）、是否达标
  ## 各席发言           按 seq 顺序，保留原文，不许改写观点
  ## 说明               数据窗口、未取到的项、成本量级

硬约束
  - 谁扮谁以 panel__claim 的返回为准；不要绕过协调者直接调某个角色的 tool（会被判未知工具）。
  - 发言只允许用各席位自己产出的内容；不许替别人写、不许编数字；证据缺什么就写缺什么。
  - 没有 LLM_TOKEN 时发言是「模拟·未配模型」：链路可以跑，但报告里必须标明这是空观点。
  - 报告里每个数字都要带日期；取不到的写「未取到」，不许猜。
```

---

## 为什么是这套流程

- 角色分配由**协调者**（MCP server）记录在 SQLite 里，`claim` 是原子的：先到先得，后到的被拒；
- 每个 sub agent 只挂 `panel__*` 六个工具，看不见别人的席位工具，也就无法冒充；
- 发言仍由 **Hub 上的 worker** 执行（模型 Key、提示词、技能都在那边），协调者只做分配与抄表；
- `panel__read` 按 `seq` 增量读，多个 sub agent 之间是「真看得见前文」，不是各说各的。

## 对应的本地一条命令

不想让 Harness 编排、只想本地跑一遍，用同一条链路：

```bash
python examples/detective_panel/run_autopilot.py "{{议题}}"
```

它做的就是上面二、三、四步：起 Hub + worker → 每个角色起一个协调者客户端 → claim →
read/speak → 出报告。跑完还会把这段提示词按当前议题填好打印出来。