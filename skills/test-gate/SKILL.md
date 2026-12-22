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

## 隔离（默认开启，优先 namespace，不能跑才降级）

每个分片都是一次 `run_shard`，`auto` 会先实际探测 `bwrap` 能否创建 namespace：

- **高安全 `namespace`**：`bwrap --unshare-all` 新建 mount/user/PID/network/IPC/UTS
  namespace；只把当前沙箱副本挂到 `/sandbox`，系统库只读挂载，`/root`、`/home`、
  原仓路径和宿主 `/tmp` 不可见。高安全后端用整体复制，不挂 worktree 的 `.git` 指针；
  默认不共享网络。
- **低安全 `process`（降级）**：`bwrap` 不可用时退回 worktree/copy + 环境白名单 +
  独立 `HOME`/`TMPDIR`。它能防误写仓库、缓存和用户目录，**不能**防绝对路径写宿主、
  联网或资源耗尽。
- **探测与降级**：`auto` 探测失败且 `allow_degraded=true` 时降级，并在回执里标记
  `degraded: true` 和 `fallback_reason`；`backend: "bwrap"` 或 `allow_degraded: false`
  时直接 `sandbox_failed`，不会退回原地执行。
- **收尾**：namespace/副本随沙箱销毁；worktree `remove --force` 失败补 `prune`，不在
  源仓留元数据。
- 回执里的 `sandbox` 写明 `isolation_level`、`host_isolated`、`network_isolated`、
  `degraded`、`fallback_reason`；报告只展示级别和降级状态，不展示路径。
  沙箱启动失败时 `backend` 与 `isolation_level` 都是 `failed`，报告也会显示
  `failed`，不会和主动关闭隔离的 `none` 混淆。

`bwrap` 需要内核允许 unprivileged user namespace；`backend: "docker"` 等容器后端仍未
实现，规则校验和直接构造 `Sandbox(backend="docker")` 都会直接报错而不是静默降级。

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

### sandbox 段（都可省，默认开启 + auto 优先 namespace）

```json
{"sandbox": {"enabled": true, "backend": "auto", "copy": "auto",
             "allow_degraded": true, "network": false,
             "env": {"DATAHUB_ROOT": "{sandbox}/data"}}}
```

- `enabled`：开关。
- `backend`：`auto`（先 bwrap，再按 `allow_degraded` 决定是否降级）、`bwrap`
  （强制 namespace）、`worktree`/`copy`（强制低安全后端）。
- `allow_degraded`：仅 `auto` 生效；设为 false 时 bwrap 不可用直接失败。
- `network`：仅 namespace 后端生效；false 时使用独立 network namespace，不联网；
  true 时用 `--share-net` 保留宿主网络（会降低隔离）。
- `copy`：低安全后端用；`auto`（git 走 worktree）或 `copy`（整体复制）。
- `env`：额外环境变量；`{sandbox}` 在 namespace 下指向 `/sandbox`，在 process 下
  指向宿主机上的沙箱根——把项目的数据目录指进沙箱，测试就不会碰真实数据。
