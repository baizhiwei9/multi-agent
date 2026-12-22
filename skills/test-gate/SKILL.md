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
