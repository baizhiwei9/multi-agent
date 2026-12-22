# 密钥与脱敏：上传前必须过的一道门

这个仓库要发给别人用，**任何真实密钥都不许进 git**（进了就等于公开，删掉也会留在历史里）。

## 1. 放哪：三种合法位置

| 类型 | 放哪 | 进 git 吗 |
|---|---|---|
| 模型 Key（`sk-…`） | 面板 `config/llm.local.json`；每个 AK app 的 `config/llm.local.json`（已 gitignore）或 `export LLM_TOKEN=…` | ❌ |
| GitHub Token | 本机 `.secrets/`、`gh auth`、CI secret | ❌ |
| 飞书/企微/Slack webhook | 环境变量或本机凭据文件 | ❌ |

配置读取顺序（`multi_agent/integrations/llm.py`）：

```text
内置默认 ← config/llm.json ← config/llm.local.json（同目录，gitignore）
                                      ← MULTI_AGENT_LLM_LOCAL（每个 app 的私有多一层覆盖）
                                      ↑ Key 放这里，主配置只留 ${ENV:LLM_TOKEN} 占位
```

`config/llm.local.json` 已被 `.gitignore` 忽略；`config/llm.local.example.json` 只放占位符。
`MULTI_AGENT_LLM_LOCAL` 指向的文件用于多 app 共用框架但每个 app 各自一份私有 Key；
它同样必须被对应项目的 `.gitignore` 忽略。

## 2. 上传前跑一遍

```bash
python scripts/scan_secrets.py            # 扫已跟踪文件（默认，最常用）
python scripts/scan_secrets.py --staged   # 只扫暂存区（pre-commit 用）
python scripts/scan_secrets.py --all      # 连未跟踪文件一起扫（打包/发版前）
python scripts/scan_secrets.py --history  # 扫全部 git 历史（审计/发版前）
```

命中返回 `1` 并打印掩码（如 `sk-bd27…c87a`），**不回显完整 Key**。可识别的形状：
`sk-` 模型 Key、`ghp_/gho_/github_pat_`、飞书/企微/Slack webhook。

### 挂成 pre-commit（可选）

```bash
cat > .git/hooks/pre-commit <<'EOF'
#!/bin/sh
exec python scripts/scan_secrets.py --staged
EOF
chmod +x .git/hooks/pre-commit
```

## 3. 报告/日志脱敏

- 报告、审计、消息图里只写 `token_source`（`inline` / `env:LLM_TOKEN` / `none`），**不写 Key 本身**；
- 调试输出用掩码：前 6 位 + `…` + 后 4 位；
- 错误信息里不要把请求头（`Authorization: Bearer …`）整个打出来。

## 4. 已经泄露了怎么办

1. **先轮换**（作废旧 Key），再谈清理——清理只能减少暴露面，不能收回已公开的凭据；
2. 历史清理用 `git filter-repo` / BFG，然后强推并通知所有协作者重新 clone；
3. 在 PR/issue 里贴日志时先过一遍 `scripts/scan_secrets.py`。

## 5. 测试兜底

`tests/test_no_secrets.py` 会：

- 扫全部已跟踪文件，必须干净；
- 断言 `config/llm.local.json` 在 `.gitignore` 里；
- 用"运行时拼接"的假 Key 验证扫描器确实能抓到，并验证输出只有掩码。
