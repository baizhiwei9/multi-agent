# Server Develop：开发 → 代码评审 → 测试 → 打回 → 发布

这条示例接在 multi-agent 的**园区管理面板**里：在页面输入开发需求，DSH harness
的开发经理 Supervisor 先评估复杂度，按复杂度用 DSH 原生 `subagent` 工具开
1–10 个开发子 Agent 并行开发，再汇总；随后真实调用 `code-review`（变更集评审）
与 `test-gate`（发布前测试）。有问题就把发现回传给**同一个 Supervisor 会话**
继续修，直到评审和测试都通过，最后生成带 DAG 调用图的发布包。

页面在启动前还会做**前置检查**：按需求/仓库判断需要的外部工具（例如 exe 需要
PyInstaller，APK 需要 JDK/Gradle/Android SDK），逐项显示是否已安装；缺失时提示
安装、可自动安装的 Python 包可由页面一键安装，也可以明确选择跳过（只交付源码 zip）。

## 目录

```
examples/server_develop/
├── README.md                 本文件
├── run_demo.py               离线示例 / --dsh 真调用
└── fixture/
    ├── ticket.json           示例需求 + 离线补丁（带 ticket_id/edits）
    └── repo/                 最小服务端仓库（基线故意留 2 个问题 + 测试）
```

## 跑一遍

```bash
# 离线：用 ticket.json 的补丁开发，但仍真实跑代码评审与测试
python examples/server_develop/run_demo.py

# 真调用 DSH harness（会消耗模型额度；需要 dsh CLI 和可用 sdk profile）
python examples/server_develop/run_demo.py --dsh \
  --requirement "给 POST /v1/player/ban 加管理员/服务鉴权，并补齐登出接口"
```

产物在新生成的 `examples/server_develop/out/server_develop/` 下：

- `rounds/<n>/dev.json`：该轮开发总结与改动文件；
- `rounds/<n>/code_review.json`：reviewer 的 findings/verdict；
- `rounds/<n>/test/release_test_report.*`：release 阶段测试报告；
- `release/`：通过后的 `patch.diff`、`release_report.md`、`manifest.json`
  以及最后一轮评审/测试证据；同时生成 `server-develop-*.zip`，`app/` 目录就是
  开发后的完整仓库，解压即可使用（页面也有“下载压缩包”按钮）。
- `call_graph.json` / `call_graph.md`：Supervisor → 实际开发子 Agent → 汇总 →
  评审/测试/门禁/发布的 DAG 调用图；`pipeline_map.png` 是同一张图的现成框架图。

## 判定

- 只有 `code-review` verdict=`pass` 且 `release` 阶段 `test-gate` verdict=`pass`
  才生成发布包；
- `suspect`/`fail`、测试失败/错误、没有可用测试都不会被当作通过；
- 达到最大轮次仍未通过时流程标记 `failed`，不生成发布包，页面保留每轮证据；
- 开发总是在隔离副本上做，不会改 `fixture/repo` 或目标源仓库。

页面集成与接口见 `docs/PANEL.md` 的 Server Develop 一节。
