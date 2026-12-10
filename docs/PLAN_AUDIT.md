# 规划草图裁决（plan_audit）：派单前的「能不能做 / 能不能验」

> 与 `docs/AUDIT_INTERFACE.md` 的分工：`auditor` 管**末端**（报告写完查口径/占位/日期），
> `plan_audit` 管**派单前**（草图能不能做、每个子任务有没有可机器判定的验收标准）。
> 两者共用同一套「引擎通用、口径按项目声明」的插件范式（见 `audit_profiles.py`）。

一句话：**Supervisor 有提议权，审计有否决权，谁都不能跳过对方。**
草图没有审计签字就派不出去；审计判不了必须说判不了；Supervisor 可以覆盖，
但异议原文和覆盖理由会随交付物一起留痕。

## 1. 为什么放在派单前

拆歪的任务，执行者会高效地做错。末端审计只能发现「不对」，变不成「对」。
而且框架原有的 `acceptance`（`supervisor/assign` 派工单上的字符串数组）机器判不了，
于是「能不能验收」这件事本身没人验；审计只有 `pass/warn/fail` 三值，
判不了的情况会被压成 warn 放过去。

```
Supervisor 出草图 ─► plan_audit/gate 逐项裁决 ─► 冻结契约 ─► supervisor/assign 派单
                          │                              ▲
                          ├─ 每个子任务至少一条可机器判定的判据
                          ├─ 判不了 → UNDETERMINED + 置信度，不默认放行
                          ├─ 依赖/接口/不可逆动作 → 一票否决，覆盖也不放
                          └─ 其余可覆盖，但异议 + 覆盖理由进台账（append-only）
```

## 2. 数据契约

### 2.1 草图（draft）

`gate` 吃三种上游形状：显式 `items`、派单 `workstreams`、ChainScope 的 `cards`。
归一后每个子任务：

| 字段 | 含义 | 缺失后果 |
|---|---|---|
| `task_id` | 子任务 id | 自动生成 |
| `capability` / `action` | 派单路由 | 无 capability → `capability_missing`，一票否决 |
| `depends_on` | 上游 task_id 列表 | 指向不存在/自依赖/成环 → 一票否决 |
| `inputs.from` | `[{task, field}]` 接口引用 | 上游声明了却对不上 → 一票否决；上游没声明 → UNDETERMINED |
| `outputs` | 本任务声明的输出字段 | 见上 |
| `acceptance` | 验收标准（字符串或判据对象） | 空且口径无默认 → `acceptance_missing`，一票否决 |
| `irreversible` / `approval` | 不可逆动作与批准 | 无 approval → 一票否决 |

### 2.2 判据（criterion）：三型，没有第四型

| kind | 必填 | 结论 | 固有置信度 |
|---|---|---|---|
| `assert` | `check`（内置检查名）或 `command` | 布尔 | 0.9 |
| `compare` | `baseline`，可选 `tolerance` | 结构化 diff | 0.85 |
| `score` | `rubric` + 数值 `threshold`，可带 `confidence` | 阈值判定 | 0.6（可被显式覆盖） |

- 只写一句自然语言 → `kind=unstructured`，**不可机器判定**，判 UNDETERMINED。
  这不是「没有标准」，是「有标准但验不了」，所以不是 INFEASIBLE。
- `score` 的 `confidence` 低于口径 `min_confidence`（默认 0.7）→ `low_confidence`，UNDETERMINED。
- 判据来源标 `draft`（规划者自报）或 `profile_default`（口径注入）。
  **口径注入是技能继承的关键**：ChainScope 的任务卡不带 acceptance，
  由 `chain_scope` 口径按研究契约补上「字段契约 / 溯源字段」两条断言。

> 置信度口径说明：当前实现用的是**声明值 + 类型固有值**，不是多次重跑的一致率实测。
> 接评分型判据的执行期验收时，应把实测一致率回填进 `confidence`。

### 2.3 四值裁决与三种放行路径

| verdict | 含义 | disposition |
|---|---|---|
| `FEASIBLE` | 能做，判据全部可机器判定 | `cleared` |
| `FEASIBLE_WITH_CONDITION` | 能做，有前置条件 | `cleared_with_condition`（条件写进契约） |
| `INFEASIBLE` | 做不了 | `blocked`，或被覆盖为 `overridden` |
| `UNDETERMINED` | 审计判不了 | `blocked`，或被覆盖为 `overridden` |

**没有第五种结论，也不许把 override 写成「已通过」。**
`overridden` 的子任务带 `known_risk`，且 `confidence_cap = 审计原置信度`
（争议没解决，只是被越过）；整单交付状态降成 `PASS_WITH_RISK`。
`UNDETERMINED` 被覆盖的，还进 `summary.unverified`——**未经验收放行，不计入通过率**。

### 2.4 一票否决（`non_overridable_codes`）

`acceptance_missing` / `dependency_missing` / `dependency_cycle` / `self_dependency`
/ `interface_mismatch` / `irreversible_unapproved`，以及各口径追加的
（`chain_scope`: `fields_contract_missing`；`balance_sheet`: `unit_unknown`；
`debate`: `risk_veto`；`pick`: `untradable`；`spec`: `destructive_migration`）。

经验分界：**越能事后发现的问题越允许覆盖；越不可逆的越必须一票否决。**

### 2.5 覆盖（override）

```python
gate(draft, overrides=[{"task_id": "T3", "by": "supervisor",
                        "reason": "缺 X 数据源由下游 T5 的公开检索承担"}])
```

`by` / `reason` 缺一即覆盖无效，仍然拒派（记 `override_invalid`）。
命中一票否决时记 `override_vetoed`，Supervisor 无权覆盖。

## 3. 改版、重规划、台账

- **改草图即失效**：`verify_frozen(record, draft)` 比对草图指纹，变了返回
  `{"ok": False, "reason": "draft_changed"}`。不允许「改一点就沿用旧签字」。
- **旧结论留痕不删除**：传 `previous` 会在新记录里写 `supersedes`，
  台账追加一条 `superseded`——能看出问题是被解决了，还是被绕过去了。
- **重规划上限 2 轮**：`round_no > MAX_REPLAN_ROUNDS` 直接 `escalated=True`，
  不再让规划者自己改。
- **台账只追加**：`Ledger` 每条带 `prev_hash` + `hash`，`verify()` 能发现篡改。
  覆盖是在原异议上追加 `override` 字段，原 `statement` 一个字不动。

## 4. 规划报告：随交付物产出，六节固定顺序

`persist(record, out_dir)` 落两份：`plan_audit.json`（机器读）+ `plan_audit.md`（人读），
带台账时再加 `plan_audit_ledger.json`。`section(record)` 生成 Markdown 章节：

1. 交付结论与状态（PASS / PASS_WITH_RISK / BLOCKED）
2. **分歧摘要**（覆盖数 / 判不了数 / 未经验收放行 / 判据覆盖率 / 前置条件）——不许埋在后面
3. 草图与冻结契约（指纹、冻结时间、轮次、取代关系）
4. 逐项裁决表（结论 / 置信度 / 放行方式 / 可机器判判据数 / 条件）
5. **反对意见留痕**（审计原话 + 证据 + 处置 + 覆盖人与理由）
6. 重规划与残余风险

## 5. 技能怎么继承

引擎在 core，**技能只声明差异**；不声明的一律落 `default`，
所以没接的技能也自动有「派单前必审」。

```python
# projects 子类：与 audit_project 平级的一个声明位
class ChainScopeProject(Project):
    audit_project = None
    plan_audit = "chain_scope"      # 不写就用 default

# 新技能：写一个口径子类并注册，不改引擎、不改 Coordinator、不改 Hub 协议
from multi_agent.integrations import plan_profiles

class MySkillPlanProfile(plan_profiles.PlanProfile):
    name = "my_skill"
    def default_criteria(self, item):
        return [plan_profiles.criterion("assert", "产物字段齐全", check="fields_present")]

plan_profiles.register(MySkillPlanProfile())
```

现有口径：

| 口径 | 服务的技能 | 派单前卡什么 |
|---|---|---|
| `default` | 所有未声明技能（含 `adversary`、`equity_pick`、`game_server_*` 等零审计流水线） | DAG 闭合 + 判据可机器判 |
| `chain_scope` | ChainScope | 字段契约 + 未获取口径 + 份额/CR5 必须带 url+query |
| `balance_sheet` | BalanceAI | 勾稽恒等式 + 单位量级（单位表复用 `audit_profiles`，不另抄） |
| `debate` | debate_stock / adversary | 席位引用数 + 分歧度 + 风控否决不可覆盖 |
| `pick` | equity_pick | 同类去重 + 可交易性 |
| `spec` | game_server_* | 接口七字段 + 验收项必须有文档依据 + 破坏性迁移不可覆盖 |

`Project.describe()` 新增 `plan_audit`（声明值）与 `plan_audit_profile`（实际生效值），
没接的技能会显示 `default`——**继承有没有生效，可直接查**。

## 6. 派单硬闸与 DAG 接法

`supervisor/assign` 收到 `plan_gate` 记录但未冻结时直接拒派，不产出派工单；
冻结时把契约里的判据透传成派工单的 `criteria`，并带上 `known_risk`。

流水线里用 `depends_on` + `when` 表达「没冻结就不跑」，不需要改 Coordinator：

```python
_FROZEN_WHEN = {"step": "plan_gate", "path": "result.frozen", "op": "eq", "value": True}

{"name": "plan_gate", "capability": "plan_audit", "action": "gate",
 "params": {"draft": "${steps.plan.result}", "profile": "chain_scope",
            "out_dir": "${params.out_dir}", "overrides": "${params.plan_overrides}"},
 "depends_on": ["plan"]},
# 下游每个步骤：depends_on 换成 plan_gate，加 "when": dict(_FROZEN_WHEN)
```

`register(runtime)` 会挂 `plan_audit` 的 `gate/verify/report/profiles`，
并在 `auditor` 上加 `plan_gate` 别名——只注册了 auditor 的 Agent 不用改启动命令。

## 7. 模型档位建议（尚未实施）

规划/派单是「本质复杂性」，执行是「偶发复杂性」：建议 `config/llm.json` 增一档
`profiles.plan` 挂推理模型，执行位保持轻量，末端裁决可降档配 rubric。
本模块本身**零 token**，全部是规则；要模型参与的是评分型判据的打分那一端，属于执行期验收。
注意推理模型通常不接受 `temperature`，且 `reasoning_content` 应落盘供返工核查。

## 8. 验收指标

`gate` 的 `summary` 即规划质量的可测指标，进报告分歧摘要：
`criteria_coverage`（有机器可判判据的子任务占比）、`override_rate`、
`undetermined_rate`、`criteria_machine/criteria_total`、`unverified`、
`overridden`、`conditions`。

测试：`tests/test_plan_audit.py`（缺标准拒派 / 判不了显式暴露 / 覆盖留痕 /
一票否决 / 改版失效 / 台账防篡改 / 重规划上限 / ChainScope 任务卡继承 / 报告章节）、
`tests/test_plan_accept.py`（执行期验收四态 / 未实现检查判不了 / 置信度封顶 /
同一份契约贯穿裁决与验收）。
ChainScope 侧：`MultiAgentFramework/ChainScope/tests/test_plan_gate.py`。

## 9. 执行期验收（plan_accept）

`plan_audit` 管派单前，`plan_accept` 管执行后：**拿同一份冻结契约，对实际产物逐条判定**，
不在验收时补定义、不改标准。

```python
from multi_agent.integrations import plan_accept
result = plan_accept.accept(gate_record, artifacts={"T1": artifact}, scores={...})
md = plan_accept.acceptance_section(result)      # 报告里的「执行期验收」章节
```

四态：`PASS / FAIL / LOW_CONFIDENCE / UNJUDGEABLE`。
任一 FAIL → 整单 `FAIL`；有判不了或低置信或覆盖派单 → `PASS_WITH_RISK`（**不是 PASS**）。

已实现检查（`CHECKS`，可用 `register_check` 补项目自己的）：

| check | 判什么 |
|---|---|
| `fields_contract` | 契约字段填了算数，没填但进 missing 也算数；**既没填也没披露 = FAIL**（缺数据不判失败，瞒着缺数据才判失败） |
| `provenance_fields` | source 非空、degraded 为布尔；标了「未配模型/未查证」就必须 degraded=True |
| `identity` | 勾稽恒等式，白名单 AST 求值（不 eval），相对容差默认 1e-6 |
| `unit_magnitude` | 单位与量级，单位表复用 `audit_profiles` |
| `min_citations` | 一手引用数下限 |
| `dedup` / `tradable` | 同类去重 / 可交易性 |
| `source_url_required` | 数字/份额类陈述必须带 url + query；**有数字却没来源 = FAIL**（不是判不了）；产物无数字则不需要来源 |
| `freshness_window` | 新闻时效：`as_of` 距今超过窗口（`window_days`，默认 1）判 FAIL；**没有 as_of 就是判不了，不默认新鲜** |
| `fact_inference_split` | 事实与推断分开：`claims` 每项标 `type: fact/inference`，或 `facts`/`inference` 两段；fact 段出现推断口吻（预计/有望/或将/可能…）判 FAIL；两种结构都没有判不了 |
| `citation_tier` | 来源等级：gov/国际组织 = 1，权威媒体 = 2，其他 = 3；低于 `min_tier`（默认 2）判 FAIL；无引用判不了 |

诚实边界：

- **表外的 check（如 `spec_check`）一律 UNJUDGEABLE**，不默认通过；`command` 型判据
  需执行器真实运行后回填，本模块不替它下结论。
- **评分型判据本模块不打分**：分数由评分器/模型经 `scores={criterion_id: 分数}` 传入，
  没分就是 UNJUDGEABLE；过了阈值但置信度低于 `min_confidence` → LOW_CONFIDENCE。
- 缺产物、缺基准、缺比对字段都是 UNJUDGEABLE，并给出缺什么的证据。
- `known_risk`（被覆盖派单）的子任务，验收置信度封顶为 `confidence_cap`，
  报告中标注「已封顶」。

动作：`plan_audit/accept`（或 `auditor/acceptance` 别名）、`plan_audit/acceptance_report`。
ChainScope 流水线在 `synthesize` 后插 `acceptance` 步骤，报告同时吃 `log` 与 `acceptance`，
`--local` 同源执行并落 `plan_acceptance.json`。
