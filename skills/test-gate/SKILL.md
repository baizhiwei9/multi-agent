---
name: test-gate
description: 发布前跑整个项目的测试并给结论：plan 切片 → 并行跑片 → 合并报告（md/html/json）+ 退出码。阶段 pre_push/release/nightly；发布规则由项目自己写在 release.gate.json。用于「上线前跑一遍测试」「出测试报告」「测试闸门」。
tags: test, release, gate, pytest, parallel
---

# 发布前测试闸门（tester 角色）

能力：`multi_agent.integrations.release_test`（`tester/plan`、`run_shard`、`report`、`policy`）。
接线：游戏发布链 `audit → release_plan → release_test(foreach) → release_report → gate`。

## 什么时候用

- **发布前**：`--stage release`（默认，严格：必须有测试且全通过）。
- 推送前快跑：`--stage pre_push`（2 片、宽松）。
- 夜间全量：`--stage nightly`（8 片、长超时）。
- 提交时不要跑它；提交只跑 `code-review`。

## 跑法

```bash
# 独立运行：plan 切片 → 线程池并发跑片 → 汇总三份报告
python -m multi_agent.integrations.release_test \
  --repo /path/to/repo --stage release --out /path/to/report

# 控制并发度（默认 4；--concurrency 1 为串行）
python -m multi_agent.integrations.release_test \
  --repo /path/to/repo --stage release --concurrency 4 --out /path/to/report

# 机器可读
python -m multi_agent.integrations.release_test \
  --repo /path/to/repo --stage pre_push --out /path/to/report --json
```

## 并发跑片

- CLI 用线程池并发执行各分片（每片本身是独立 pytest 子进程），`--concurrency` 默认 4。
- `pool.map` 保序，报告分片顺序与 plan 的 `s1..sN` 一致；`--concurrency 1` 可回退串行。
- Hub 流水线里的 `release_test` 仍通过 `foreach` 逐片派单并发执行。

## 隔离（默认开，每片一份）

每个分片都是一次 `run_shard`，默认自带隔离；多 agent 并发跑片时互不相干。

- **代码副本**：git 仓走 worktree；工作区有未提交改动时用 `git stash create` 造临时
  commit（不改工作区），未跟踪文件逐个复制。非 git 目录整体复制。
- **环境副本**：子进程只拿白名单变量（PATH/LANG/TZ/代理/证书），`HOME`、`TMPDIR`、
  `XDG_*` 全指向沙箱根，`PYTHONPATH` 指向副本，`PYTHONNOUSERSITE=1`。
- **收尾**：worktree `remove --force` + 删沙箱根；失败补 `prune`，不在源仓留元数据。
- **失败即失败**：沙箱起不来返回 `sandbox_failed`，**不会退回原地执行**——退回去等于静默
  失去隔离。
- 回执里的 `sandbox` 字段写明 `isolated/backend/root/dirty`，报告不展示路径。

容器后端（docker/podman）未实现：本机无运行时，写了也跑不起来；CI 的 GitHub runner
本身是一次性容器。要加只需新增 backend，`run` 契约不变。

## 判定与产出

- 退出码：`0` 通过 / `1` 未通过 / `2` 参数、规则或依赖错——CI 只认这个数。
- 报告：`release_test_report.md`（人读）、`.html`（自包含）、`_summary.json`（给 gate 用）。
- 三态证据裁决：`pass → VERIFIED`、`fail → NOT VERIFIED`、`empty` / 分片不完整 → `INCONCLUSIVE`；
  写在 `evidence_state` 和报告首部。**退出码不变**（0/1/2），只多一层“证据到不到底”的语义。
  口径引自 pstack 的 `/verify-this`（MIT，见 `docs/THIRD_PARTY_NOTICES.md`）。
- 空仓在 release 阶段不算通过（verdict=empty）；gate 收到 fail 直接 block，empty/缺失只 warn。

## 项目自己的规则

`<repo>/release.gate.json`：`patterns`、`extra_args`、`stages`（覆盖片数/超时/严格度）；
不写走默认，写坏直接失败，不静默退回默认。项目之间规则不互相借用。

`tester/run`（repo_tests）同样默认隔离，单任务一次沙箱；显式传 `"sandbox": false`
才会原地跑。

### sandbox 段（都可省，默认开启）

```json
{"sandbox": {"enabled": true, "copy": "auto", "backend": "auto",
             "env": {"DATAHUB_ROOT": "{sandbox}/data"}}}
```

- `enabled`：开关；`copy`：`auto`（git 走 worktree）或 `copy`（整体复制）。
- `env`：额外环境变量，值里的 `{sandbox}` 替换成沙箱根——把项目的数据库/数据目录
  指进沙箱，测试就不会碰真实数据。
- `backend`：`auto`/`worktree`/`copy`；写 `docker` 等会直接报错（容器后端未实现，
  不接受静默降级）。
