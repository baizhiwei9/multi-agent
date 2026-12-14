# 跨领域开发能力（游戏 / 互联网 / APK）

框架原本只为股票线服务。这个分支补上「框架能不能做别的开发」里真正缺的两块，
并把已有的一块说清楚。**核心编排层没动**：Hub 注册表、Coordinator DAG、DBManager
唯一写入口、Auditor、Supervisor 全部复用 —— 这三条业务线是"挂"上来的，不是抄进来的。

| 领域 | 现状 | 入口 | 缺什么 |
| --- | --- | --- | --- |
| 游戏服务端 | **已有**（`docs/GAME_SERVER.md` 整条 DAG） | `integrations/game_server_*.py`、`projects/bugfix_stack.py` | 无 |
| 互联网 / 前端 | **本次新增** | `integrations/tools_web.py`（capability `web_run`） | 无（缺 chromium 时降级并明说） |
| APK / Android | **本次新增** | `integrations/tools_apk.py`（capability `apk_build`） | 用户机器需有 gradle/adb |

---

## 1. 三条线各自解决什么

原有三个工具把"代码层"包住了，缺的是"跑起来对不对"：

- `dev_tools` —— 读代码（read_file / grep_code / list_dir，只读，路径不出仓）
- `runner` —— 跑脚本（.py 白名单、shell=False、超时 kill、输出 8KB 截断）
- **`web_run`** —— 页面真跑起来了吗（起服务 / 访问 / 抓 console 错误 / 截图）
- **`apk_build`** —— 包真打出来了吗（构建 / 安装 / 截图 / 日志）

---

## 2. `web_run`（互联网 / 前端开发）

| action | 做什么 | 关键参数 |
| --- | --- | --- |
| `check` | 自检 python / playwright / chromium，**真启动一次**才算有 | `probe_browser` |
| `serve` | 起本地静态服务（只跑 `python -m http.server`） | `root` `port` `host` |
| `probe` | HTTP 取状态码 / 标题 / 字节数 / 链接清单（`links`） | `url` `with_js` `allow_public` |
| `screenshot` | Playwright 截图到 png，**写完校验非空 + PNG 头** | `url` `out` `width` `height` `full_page` |
| `stop` | 停服务（进程组 kill，不留孤儿） | `pid` |
| `list` | 列出本进程起过的服务 | — |

`with_js=true` 才拿得到运行时错误（`console_errors` / `page_errors`）——HTTP GET 只能看静态 HTML，
这是"页面白屏但接口 200"那类问题唯一能查的地方。

**四条硬边界**：

1. 路径不出 `AGENT_RUN_ALLOW` 白名单（与 runner 同一套，同一函数）；
2. 默认只打 `127.0.0.1 / localhost / ::1`；公网必须显式 `allow_public=true`，返回值里会标出来；
3. **每一跳重定向都重检**：302 跳到公网/内网同样拒；`allow_public=true` 只放行解析后
   全部为公网的地址，`169.254.169.254`、`10/8`、`192.168/16`、`100.64/10` 等内网/保留/
   链路本地地址一律拒；浏览器侧（`with_js` / `screenshot`）用 route 拦截非白名单请求；
4. 没有 chromium 返回 `{"ok": false, "missing": "chromium"}`，**不写空白图充数**。

示例（不经 Hub，本机直调）：

```python
from multi_agent.integrations import tools_web as W
srv = W.serve("path/to/site")            # {"ok":true,"pid":..,"port":..,"url":..}
W.probe(srv["url"], with_js=True)         # 状态码 + 标题 + console 错误
W.screenshot(srv["url"], "shot.png")      # 真图
W.stop(srv["pid"])
```

---

## 3. `apk_build`（APK / Android 开发）

| action | 做什么 | 关键参数 |
| --- | --- | --- |
| `check` | 探测 java / gradle / 项目内 gradlew / adb / ANDROID_HOME | `project` |
| `build` | 调**项目内** gradlew 构建，扫 `build/outputs` 下的 apk | `project` `task` `timeout_s` `extra_args` `env` |
| `install` | `adb install -r` | `apk` `device` |
| `screenshot` | `adb exec-out screencap -p` | `out` `device` |
| `logcat` | `adb logcat -d -t N` | `lines` `package` |
| `sign` | `apksigner sign`（需 keystore；口令走子进程 env，不进 argv） | `apk` `keystore` `alias` `store_pass` |

**四条硬边界**：

1. **只跑项目内的 `gradlew`**，不跑系统 gradle、不跑任意命令（shell=False），避免"构建脚本"
   变成任意执行入口；
2. **task 与参数双白名单**：task 只允许 `assemble*` / `bundle*` / `test*` / `clean`；
   `extra_args` 只收 `--offline` / `--no-daemon` / `--stacktrace` / `--info` /
   `--console=plain` 等构建选项，`-p/--project-dir`、`-I/--init-script`、`--include-build`、
   `-D…`、`@file` 一律拒；`env` 只收 `ANDROID_*` 与 `JAVA_HOME`，`GRADLE_OPTS` /
   `JAVA_TOOL_OPTIONS` / `_JAVA_OPTIONS` 这类能改写执行面的键不放；
3. **退出码 0 ≠ 成功**：必须同时有产物。`exit_code==0` 但没有 `.apk` 时返回
   `error="no_artifact_found"`，因为最常见的原因就是 task 名写错或只跑了 clean；
4. **签名口令不进 argv**：`sign` 用 `--ks-pass env:APK_KEYSTORE_PASS`，值只放在子进程环境里，
   避免 `ps` / `/proc/<pid>/cmdline` 泄露。

本机（沙箱）实测：`java 21` 有、`gradle`/`adb` 无 —— 所以 `check` 会明确把这两个列进
`missing`，`install` 返回 `missing: adb`，不假成功。真实构建请在装了 Android SDK 的机器上跑。

---

## 4. 四条能力合成一个开发闭环

```
producer  接需求/工单
   ↓
dev       dev_tools 读代码 → edits 改代码 → runner 跑单测
   ↓        web_run 起服务 / 抓 console / 截图     ← 前端
   ↓        apk_build 构建 / 装到设备 / 截图       ← 移动端
   ↓
auditor   按仓库文档逐项核对
   ↓
风控      容量/回放/回滚（游戏线）/ 构建产物校验（APK 线）
   ↓
report    补丁 + 报告 + 文件清单
```

---

## 5. 测试

```bash
python -m pytest tests/test_tools_web.py tests/test_tools_apk.py -q
```

- `web_run`：自检、起服务→真访问→停掉、目录越界拒、默认不访问公网、拒非 http 协议、
  **截图验 PNG 头**、截图输出必须落白名单、**302 跨主机被拒**、`allow_public` 拒内网/云元数据。
- `apk_build`：自检清单、无 gradlew 报 missing、task 白名单拒任意命令、
  **退出码 0 但无产物判失败**、有产物才算成功、项目越界拒、无 adb 时 install 不假成功、
  **`extra_args`/`env` 白名单**。

截图用例在没有 chromium 的环境里**不 skip**：断言明确 `missing: chromium`（不写空白图）。
CI 另有一个装了 playwright+chromium 的 `browser` job 真跑截图 `with_js` 路径，
「CI 绿」不再只代表 degraded 分支没坏。