---
name: shell-exec
description: 在工作区执行只读命令（grep/find/wc/awk/jq 等），白名单约束、超时与截断、可审计；可选 SSH 到白名单主机执行同样的只读命令。用于查日志、搜代码、统计行数，不用于写文件、安装、提权。
tags: shell, grep, log, search, read-only
---

# shell 执行能力（只读）

## 什么时候用

- 查日志：`grep -n "disconnect" app.log | wc -l`
- 搜代码：`rg -n "logger\.(info|error)" src/`
- 看结构：`find . -name "*.log" -maxdepth 2`、`ls -lh logs/`
- 统计：`awk '{print $1}' access.log | sort | uniq -c`

## 什么时候不用

- 写文件、改文件（`sed -i`、`> file`）——不允许，直接拒
- 安装依赖、提权（`sudo`、`apt`）——不允许
- 删日志、清理目录（`rm`、`find -delete`）——不允许
- 连数据库、调 API——走对应数据能力，不走 shell

## 边界

| 项 | 规则 |
| --- | --- |
| 命令白名单 | 只放 grep/rg/find/ls/head/tail/wc/awk/sed/cut/sort/uniq/jq/cat/stat/du/file 等只读命令 |
| 危险用法 | `sed -i`、`find -exec/-delete`、`awk system()` 一律拒 |
| 目录 | 只能在 `MULTI_AGENT_SHELL_ROOTS` 之下（默认当前工作目录） |
| 超时 | 默认 30s，超时杀进程并报 `timed_out` |
| 输出 | 超过 64KB 截断，保留头尾并标注截掉多少字节 |
| 注入 | 参数里出现 `;`、`&&`、`|`（作为 shell 连接符）、`>`、`<`、反引号、`$(` 直接拒 |

## SSH（可选，默认关闭）

必须在 `MULTI_AGENT_SSH_HOSTS` 里登记主机（逗号分隔，支持 `10.0.0.*` 通配），否则直接拒、不尝试连接。连接固定 `BatchMode=yes`（禁交互密码）、`StrictHostKeyChecking=accept-new`、`ConnectTimeout=8`，不接受 `-L/-R/-D/ProxyCommand`，防止被当隧道。

## 输出结构

```json
{"ok": true, "metrics": {"rc": 0, "duration_ms": 12, "stdout_bytes": 340, "truncated": false},
 "stdout": "...", "stderr": "", "cmd": "grep -n foo app.log", "cwd": "/path", "asof": "2026-12-14 01:10:00"}
```

被拒时 `ok=false` 并给 `blocked`/`error` 原因——**不假装执行过**。