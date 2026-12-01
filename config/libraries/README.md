# 库注册：一个 YAML 一个库

放在本目录的每个 `*.yaml` 就是一个可被 Hub 调用的库。`register_all(runtime)` 一次全挂，
**无论几个库，工具始终只有两个**：`lib__catalog`、`lib__query`（`mcp.py` 按
`capability × action` 展开，动作数固定，库名是参数不是工具）。

## 字段

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 库名，同时是 `query` 的 `library` 参数值 |
| `title` | 建议 | 一句话说明，`catalog` 里回给模型 |
| `kind` | 是 | `python` / `cmd` / `http` |
| `entry` | 是 | 标量或列表；列表按序探测第一个可用的 |
| `actions` | 否 | 默认 `[catalog, query]`；只读层，写动作不开放 |

## 三种入口（入口文件不必叫 `api.py`）

```yaml
# 1) Python 库：任意 .py，只要模块里有 catalog(**kw) 与 query(dataset, **kw)
kind: python
entry: /path/to/your_lib.py

# 2) 命令行库：action 走 {action}，params 走 stdin(JSON)，stdout 回一行 JSON
kind: cmd
entry: python3 /opt/other/repo/cli.py {action}

# 3) HTTP 库：POST <entry>/<action>，body 为 params JSON
kind: http
entry: http://127.0.0.1:8800/lib
```

`entry` 里可用 `${VAR}` 引用环境变量，未设置时该项为空、自动跳过下一条。
`python` 库如果 entry 全都不存在，`register_all()` 直接抛错（启动即失败，不留到第一次查询）。

## 加一个新库

1. 在本目录放一个 `myrepo.yaml`；
2. 确认该库能回应 `catalog` 与 `query`；
3. 重启挂载 Agent 的进程即可，代码零改动。

## 怎么挂到项目上（`register_if_configured`）

入口是本目录的 YAML，**挂载动作**在项目自己的 `register()` 里：

```python
from multi_agent.integrations.library_registry import register_if_configured

register_if_configured(runtime)          # 读 config/libraries/*.yaml
register_if_configured(runtime, capability="lib2")   # 按角色分权限时换能力名
```

- **没配置就跳过**：目录不存在、或目录里没有 `*.yaml` → 返回 `{}`，进程照常起。
  这样没装 DataHub 的机器不会因为缺文件起不来。
- **可选库不在本机也能起**：python 库的 entry 一个都不存在（如 DataHub 没装）→
  只跳过这个库并打一条 INFO 日志，其它库照挂。
- **结构错误仍然抛错**：缺 `entry`、`kind` 拼错、YAML 语法坏 → 启动即失败，
  不拖到第一次查询。（`register_all()` 更严：entry 不存在也直接抛。）
- **目录可覆盖**：显式参数 → 环境变量 `MULTI_AGENT_LIB_CONFIG` → 仓库内本目录。

当前已接入：`projects/trade/stock_matt.py`、`projects/trade/futures_balance.py`
（两个交易项目各挂一份，能力名 `lib`；期货/股票分进程，互不影响）。

为什么不塞进 `bootstrap.py`：bootstrap 只管连通与命令通道，不带业务能力；
能力按项目挂才能按角色分权限（股票项目看行情库、期货项目看商品库）。

## 与 `datahub_gateway.py` 的关系

`datahub_gateway.py` 是单库专用适配器（能力名 `datahub`，另有 `series` 便捷动作），
保留兼容；新接的库一律走本目录的 YAML。同一个 Agent 上两者只挂一个，避免重复工具定义。