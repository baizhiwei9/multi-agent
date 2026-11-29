"""常驻侦探团服务：起 Hub（127.0.0.1:8787）+ N 个 worker，供 DSH 通过 MCP 调用。

    bash examples/detective_panel/start_panel.sh            # 一键（推荐）
    python examples/detective_panel/serve_panel.py --instances 8

启动后打印可直接贴进 DSH 的 MCP 配置，两种接法：

1. **一个 server 看全部能力**（单 Agent 总控）——所有 tool 都在一个 Agent 手里：
   {"mcpServers": {"detective-panel": {
       "command": "multi-agent",
       "args": ["mcp-server", "--hub", "http://127.0.0.1:8787", "--token", "<token>"]}}}

2. **一个 Agent 一个角色**（推荐，多 Agent 各说各的）——每个 Agent 的 args 只带自己的
   `--role <capability>`，再挂一个公共 `--role roundtable` 用来读/贴发言：
   {"mcpServers": {"panel-bull_policy": {
       "command": "multi-agent",
       "args": ["mcp-server", "--hub", "http://127.0.0.1:8787", "--token", "<token>",
                "--role", "bull_policy", "--role", "roundtable"]}}}

   这样 bull_policy 那个 Agent 只看得见 `bull_policy__argue` 和 `roundtable__*`，
   看不见也不敢替 `bear_valuation` 发言；几个 Agent 靠 roundtable 这张桌子互相看见。
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from multi_agent.client import AgentRuntime      # noqa: E402
from multi_agent.server import HubServer          # noqa: E402

from examples.detective_panel.project import install   # noqa: E402

HERE = Path(__file__).resolve().parent

#: 公共台账：每个 Agent 都该挂上，否则看不见别人的发言
SHARED_ROLE = "roundtable"


def _mcp_config(url: str, token: str,
                roles: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    args = ["mcp-server", "--hub", url, "--token", token]
    for role in roles or []:
        args += ["--role", role]
    key = "detective-panel" if not roles else "panel-" + "-".join(roles)
    return {"mcpServers": {key: {"command": "multi-agent", "args": args}}}


def _role_names(project: Any) -> List[str]:
    """角色名清单：project.manifests() 是扁平的每条一个角色（name 在顶层），
    Hub 注册记录里则是 {"roles":[...]}——两种都认，否则面板打印不出角色。"""
    names = set()
    for m in project.manifests():
        if m.get("roles"):
            for role in m["roles"]:
                names.add(str(role.get("name")))
        elif m.get("name"):
            names.add(str(m["name"]))
    names.discard(SHARED_ROLE)
    names.discard("")
    return sorted(names)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="侦探团常驻服务")
    ap.add_argument("--host", default="127.0.0.1",
                    help="只监听回环；要跨机自己上隧道，别直接绑 0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--token", default=os.environ.get("PANEL_TOKEN") or "")
    ap.add_argument("--instances", type=int, default=1,
                    help="每个侦探席位起几个 worker（并发能力，不是讨论人数）")
    ap.add_argument("--db", default=str(HERE / "panel_hub.db"))
    args = ap.parse_args(argv)

    token = args.token or secrets.token_hex(16)
    instances = max(1, min(int(args.instances), 300))
    if instances > 32:
        print(f"注意：单进程起 {instances} 个 worker 会吃满线程与连接；"
              "生产建议每进程 ≤32，多进程/多机横向加。", file=sys.stderr)

    project = install(instances=1)     # 席位本身按 1 起；并发靠多 worker 实例
    srv = HubServer(host=args.host, port=args.port, db_path=args.db, token=token)
    srv.start_background()

    workers: List[AgentRuntime] = []
    for i in range(instances):
        rt = AgentRuntime(srv.url, f"panel-worker-{i}", project.manifests(),
                          token=token, concurrency=4, poll_wait=1)
        project.register(rt)
        rt.start()
        workers.append(rt)

    url = srv.url
    print(f"Hub 已起：{url}（token 已注入，不打印全文）")
    print(f"worker：{len(workers)} 个，席位：{len(project.manifests())} 个")
    print()
    print("── 接法一：一个 Agent 拿全部能力（单 Agent 总控）──────────────")
    print(json.dumps(_mcp_config(url, token), ensure_ascii=False, indent=2))
    print()
    print("── 接法二：一个 Agent 一个角色（推荐）───────────────────────")
    print(f"每个 Agent 只挂自己的角色 + 公共台账 {SHARED_ROLE}；"
          f"发言用 `roundtable__post`，读前文用 `roundtable__read`。")
    for role in _role_names(project):
        print(f"\n# Agent 角色：{role}")
        print(json.dumps(_mcp_config(url, token, [role, SHARED_ROLE]),
                         ensure_ascii=False, indent=2))
    print()
    print("整局入口仍在 `debate__run`（单 Agent 跑完）与 `report__build`（出报告）；"
          "单席调用见各角色 tool。")

    stop = {"flag": False}

    def _sig(_s, _f):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        while not stop["flag"]:
            time.sleep(0.5)
    finally:
        for rt in workers:
            rt.stop()
        srv.stop()
        print("已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())