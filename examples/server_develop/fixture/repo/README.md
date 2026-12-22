# Server Develop 示例仓库

一个最小服务端仓库：`server.py` 里是路由表与玩家接口，`tests/test_server.py`
覆盖登录、鉴权、封禁与登出。基线故意有两个问题：

1. `POST /v1/player/ban` 没有鉴权；
2. 缺少 `POST /v1/player/logout`。

运行 `examples/server_develop/run_demo.py` 时，示例补丁会先修这两个问题，
然后系统真实调用 `code-review` 与 `test-gate`，全部通过后生成发布包。
**不要在这个目录上直接跑开发流程**——开发总是在隔离副本里进行。
