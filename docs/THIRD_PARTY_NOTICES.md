# 第三方来源与许可

本项目包含对下列第三方作品的**口径改写**（规则、协议、判词），不是代码拷贝。
原作品均为 MIT 许可，保留其版权与许可声明。

## pstack

- 仓库：`cursor/plugins` 的 `pstack/` 目录
  <https://github.com/cursor/plugins/tree/main/pstack>
- 作者：poteto（Cursor）
- 许可：MIT（见 `pstack/LICENSE`，Copyright (c) 2026 poteto）
- 本项目引用与改写的位置：

| 本项目的改动 | 引用的 pstack 文件 | 改写程度 |
|---|---|---|
| `multi_agent/integrations/code_review.py` 的 `proof_gate` / `_rerun_proof`，以及 `skills/code-review/references/llm-review-protocol.md` | `pstack/skills/interrogate/SKILL.md` | 取其「发现必须带可复现命令与输出、主线程重跑后才算数、未证实即丢弃」的协议，改成 Python 里的确定性门槛 |
| `code_review.py` 的结构类规则（文件跨 1000 行、分支堆积、薄包装） | `cursor-team-kit/skills/thermo-nuclear-code-quality-review/SKILL.md` | 取其量化红线，改成三条可机械判定的检查 |
| `code_review.py` 的 `suppression_no_reason` / `long_justification` | `pstack/agents/comment-sicko.md` | 取其白名单与「抑制器要查规则」的语义，改成行级检查 |
| `release_test.py` 的 `evidence_state` 三态 | `cursor-team-kit/skills/verify-this/SKILL.md` | 取其 VERIFIED / NOT VERIFIED / INCONCLUSIVE 裁决，映射到测试闸门的 pass/fail/empty |
| `multi_agent/guard.py` 的 `PRINCIPLE_OF` | `pstack/skills/principle-prove-it-works/`、`principle-explain-the-number/`、`principle-test-behavior-not-implementation/`、`principle-encode-lessons-in-structure/` | 取四条原则的名字与判据，翻成判词表 |

MIT 许可要求：再分发时保留上述版权声明与许可全文。原始许可文本见
<https://github.com/cursor/plugins/blob/main/pstack/LICENSE>。