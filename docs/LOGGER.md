# 日志官（logger）：把「遗憾」记成下一次的待办

> 一次运行不再只出「报告」：Report 看结论，**日志看遗憾**，调用框架图看链路。
> 三者都由 Worker 以 `capability/action` 命令产出（Hub 路由，HTTP / TCP），
> 没有大模型互相 @，也没有模型参与日志归类。

## 1. 它解决什么问题

开发/跑技能时总会遇到「这次没做好」：DataHub 没有某个序列、某步骤降级、
送审件被截断、某个算法还能再调。Supervisor 只管送审、Reporter 只管写报告、
审计官只管挑错——**没人负责把这些遗憾留给下一次**。

日志官插在 **Supervisor 之后、Reporter 之前**，接一次：

```
… ─► supervisor/ledger（送审台账）
        ─► logger/record（遗憾 → 台账 → 日志 + 调用框架图）
              ─► report/build（报告）
```

## 2. 三类遗憾

| 类别 | 代号 | 典型来源 | 下次怎么用 |
| --- | --- | --- | --- |
| 数据 / 能力缺口 | `gap` | `data_ok=false`、`degraded`、`no_source`、步骤 failed/skipped、DataHub 取不到 | 补数据源/补接口后重跑 |
| 可继续开发 | `dev` | 调用方显式提交（Balis AI、游戏框架、技能跑完主动交） | 排进下一轮开发 |
| 可继续优化 | `opt` | 送审截断、引用超限、回退路径、审计 warn | 调参/拆件/去回退 |

## 3. 三件产物

一次运行（带 logger 的流水线）落三类文件：

| 产物 | 谁产 | 文件名 | 内容 |
| --- | --- | --- | --- |
| 报告 | Reporter | `release_report.md` 等 | 本次结论、闸门、审计 |
| **调用框架图** | logger（`observability/pipeline_map.py`） | `pipeline_map.png`（+ `.json`） | 步骤 DAG、依赖边、每步真实终态（成功/降级/跳过/失败） |
| **日志** | logger | `logger_log.md` | 本次新增、跨 run 未解决、已补齐、复发、统计 |

台账本体 `logger_backlog.json` 跨运行累积；`pipeline_map.json` 存节点/边/层级，便于复算。

**一起交给 Reporter**：日志官的 `logger/record` 是 Reporter 的上游——报告步骤
`depends_on` 里包含 `log`，并把 `log.result` 传进报告模板。因此报告里固定有
「日志与调用框架图」小节（本次遗憾计数 + 前三条未解决项 + 三个文件名），
发布包的 `manifest.json` / `checksums.sha256` 也把 `logger_log.md`、
`pipeline_map.png`、`pipeline_map.json`、`logger_backlog.json` 一并收录。
调用框架图在 run 结束时会被 Coordinator 用最终终态重画，哈希由
`refresh_manifest()` 同步，`sha256sum -c` 仍然通过。

> **两段出图**：日志官在流水线中途先画一张（此时 Reporter 还没跑，图上标"待跑"），
> 流水线声明 `"render_map": True` 后，Coordinator 在 run 结束时用**最终终态**覆盖同一张图。
> 因而最终 `pipeline_map.png` 上每步都是真实结果；画图失败只记 warning，不改 run 结论。

## 4. 命令契约

全部走 Hub 的 `capability/action`，日志官是一个普通 Worker 进程：

```bash
multi-agent project agent --hub http://127.0.0.1:8787 --token ... --name logger
```

| 动作 | 入参（关键项） | 回包 |
| --- | --- | --- |
| `logger/record` | `out_dir`、`backlog`、`project`、`pipeline`、`regrets`、`parts`、`resolved`、`_run`（由 Coordinator 注入） | `counts`、`by_category`、`files`、`map`、`next_actions`、`markdown` |
| `logger/status` | `out_dir` / `backlog` | 未解决清单与按类别统计（不写文件） |
| `logger/resolve` | `ids` 或 `subjects`、`by` | 关单数量与被关的 id |

外部框架把遗憾交给它（**不是**让模型去找日志官聊天）：

```python
client.submit("logger", "record", {
    "out_dir": "/path/to/out",
    "run_id": run_id,                     # 外部框架自己的 run id 也可以
    "project": "balis-ai",
    "regrets": [
        {"category": "gap", "subject": "DataHub 取不到游戏经济指标",
         "detail": "只能手工抄", "next_action": "补 EDB 序列"},
        {"category": "opt", "subject": "发布报告补充回放耗时分解"},
    ],
})
```

`regrets` 支持字符串数组或对象数组；字符串没给类别时按关键词归到 `gap/dev/opt`。

## 5. 自动采集：不用调用方一条条写

`logger/record` 还会自己扫两处：

1. **上游结果**（`parts`）：递归找 `data_ok=false`、`degraded=true`、`no_source`、
   `ok=false`、`missing`、`error`、`findings[severity=error]`、`warnings`、
   `truncated`、`over_cited`、`fallback`，同一节点只记一条，不重复建账；
2. **运行状态**（`_run`）：Coordinator 在步骤 `with_run_state: true` 时注入，
   只含步骤名 / 角色 / 依赖 / 终态 / 错误 / 是否降级，**不含结果正文**，
   避免几万字过 Hub 一遍。`failed`、因上游连坐的 `skipped`、条件路径取不到值、
   `degraded` 都会记；`when` 条件不满足属于本轮正常跳过，不记账。

```python
{"name": "log", "capability": "logger", "action": "record",
 "params": {"out_dir": "${params.out_dir}", "project": "game-server",
            "regrets": "${params.regrets}"},
 "depends_on": ["ledger"], "run_on_skipped": True, "with_run_state": True}
```

## 6. 跨 run 台账：下次先看未解决

- 同指纹（类别 + 主题）只累加 `seen`，不重复建条目；
- 已关单又出现 → 自动**复发**重开，不悄悄吞掉；
- 关单只认显式 `resolved` / `resolve` / `recheck.ok`，**不会因为这次没采到就自动关**；
- 台账坏掉时先备份成 `*.corrupt` 再从空台账起，不静默覆盖。

下次运行看账：

```bash
# 看还有哪些没补
multi-agent router submit logger status '{"out_dir": "..."}'   # 或直接调 Worker
# 补完后关单
multi-agent router submit logger resolve '{"ids": ["L-0003"], "by": "补 EDB 序列后复核"}'
```

## 7. 模型：默认 0 token，要用就中档

日志归类是纯规则，**默认不调模型**。确实要一段归纳时，显式 `llm: true`，
走 `llm/chat` 的 `logger` 档：

```json
"logger": {
  "_doc": "日志官归纳档：用中档模型（Flash）即可，不用辩论档的 V4-Pro",
  "model": "deepseek-ai/DeepSeek-V4.1-Flash",
  "token": "${ENV:LLM_TOKEN}"
}
```

模型只做「哪三条最该先补」的归纳，**不改台账**；调用失败只在日志末尾标注
`模型归纳未完成`，台账与日志照常落盘。

## 8. 已接入的流水线

| 流水线 | 位置 | 说明 |
| --- | --- | --- |
| `game_server_release` | `ledger → log → report` | 发布评审三件套：报告 + 框架图 + 日志 |
| `futures_balance_debate` | `supervisor_ledger → log → report` | 期货辩论同理 |

没有接 logger 的流水线不受影响；要接就按第 5 节的步骤片段插在 Reporter 之前，
并在项目 `roles` 里加：

```python
RoleSpec("logger", ["record", "status", "resolve"], "日志官：遗憾台账 + 调用框架图")
```

## 9. 传输：全程 TCP

角色之间没有「模型互相 @」，只有 Hub 上的命令；传输层可全程走 TCP：

```bash
# Hub 同时开 TCP 监听（8790）
multi-agent serve --token ... --tcp-port 8790

# Worker 用 TCP 拨入（TCPClient / TcpTransport 同一套 call/result）
python examples/tcp_roles_demo.py --hub tcp://127.0.0.1:8790 ...
```

日志官不特殊：注册 `logger/record|status|resolve` 三个动作，Coordinator 用
`router.submit("logger", "record", ...)` 派活，结果从 `hub.result` 回传。
`tests/test_logger.py::test_record_command_works_over_tcp` 用 TCPHubServer +
TCPClient + CapabilityRouter 实测了这条链路（含 status 回读）。

## 10. 演示与验证

```bash
# 示例脚本会先把本仓根插到 sys.path[0]；机器上就算装着旧 clone 的
# multi_agent（editable install），也不会被顶掉（有回归测试守着）
python examples/game_server/run_demo.py
# out/release/gs-1042/release_report.md   报告（含「日志与调用框架图」小节）
# out/release/gs-1042/pipeline_map.png    调用框架图
# out/release/gs-1042/logger_log.md       日志
# out/release/gs-1042/manifest.json       三件套都已登记，sha256sum -c 可校验
python -m pytest tests/test_logger.py tests/test_game_server.py -q
```