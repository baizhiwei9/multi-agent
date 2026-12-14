---
name: shell-exec
description: 在工作区执行只读命令（grep/find/wc/cut/jq 等），白名单 + 参数路径双重约束、超时与截断、可审计；可选 SSH 到白名单主机执行同样的只读命令。用于查日志、搜代码、统计行数，不用于写文件、安装、提权。
tags: shell, grep, log, search, read-only
---

# shell 执行能力（只读）

## 什么时候用

- 查日志：`grep -n "disconnect" app.log | wc -l`
- 搜代码：`rg -n "logger\.(info|error)" src/`
- 看结构：`find . -name "*.log" -maxdepth 2`、`ls -lh logs/`
- 统计：`cut -d ' ' -f1 access.log | sort | uniq -c`

## 什么时候不用

- 写文件、改文件（`sed -i`、`> file`）——不允许，直接拒
- 安装依赖、提权（`sudo`、`apt`）——不允许
- 删日志、清理目录（`rm`、`find -delete`）——不允许
- 连数据库、调 API——走对应数据能力，不走 shell

## 边界

| 项 | 规则 |
| --- | --- |
| 命令白名单 | 只放 grep/rg/find/ls/head/tail/wc/cut/sort/uniq/jq/cat/stat/du/file/diff 等只读命令 |
| 脚本引擎 | 不放行 `sed`/`awk`：它们能写文件（`print > f`、`w`）或执行外部命令（`system()`），靠参数黑名单挡不干净 |
| 危险参数 | `sort -o/--output/-T`、`rg --pre/-z`、`find -exec*/-delete/-fprint*/-L/-files0-from`、`date -s`、`file -C`、`diff -o`、`grep -R`、`cut -o` 一律拒 |
| 目录（cwd） | 只能在 `MULTI_AGENT_SHELL_ROOTS` 之下（默认当前工作目录） |
| 目录（参数） | **参数里的每个路径也要校验**：绝对路径、`..` 穿越、指向目录外的软链接按真实路径判断；`cat /etc/passwd`、`grep -f /etc/passwd` 都会被拒 |
| 超时 | 默认 30s，超时杀进程并报 `timed_out` |
| 输出 | 超过 64KB 截断，保留头尾并标注截掉多少字节 |
| 注入 | 参数里出现 `;`、`&&`、`||`、`|`、`>`、`<`（作为独立 token）、反引号、`$(` 直接拒 |
| 环境 | 子进程只拿 PATH/LANG/LC_*/TZ，`HOME` 指到工作目录；不继承 token/密钥类环境变量 |

## SSH（可选，默认关闭）

四项都要配齐才会真正连接，缺一直接拒、不尝试连接：

- `MULTI_AGENT_SSH_HOSTS`：逗号分隔，支持 `10.0.0.*` 通配；host 不能含 `/;|&` 等字符；
- `MULTI_AGENT_SSH_ROOTS`：冒号分隔的远端可读目录，命令先 `cd` 到第一个目录；
- 远端命令同样是**白名单只读命令**，且参数路径必须落在上述目录内
  （`ssh host "cat /etc/passwd"` 被拒）；
- 不接受管道（一次只跑一条命令）。

连接固定 `BatchMode=yes`（禁交互密码）、`StrictHostKeyChecking=accept-new`、
`ConnectTimeout=8`，参数由本模块重新 `shlex.quote` 后再交给远端，用户参数里的
`;`/`|` 不会在远端变成 shell 运算符。

## 输出结构

```json
{"ok": true, "metrics": {"rc": 0, "duration_ms": 12, "stdout_bytes": 340, "truncated": false},
 "stdout": "...", "stderr": "", "cmd": "grep -n foo app.log", "cwd": "/path", "asof": "2026-12-14 01:10:00"}
```

被拒时 `ok=false` 并给 `blocked`/`error` 原因——**不假装执行过**。
