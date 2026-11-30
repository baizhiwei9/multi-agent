"""一条命令跑完一局圆桌：自动起 Hub + worker + N 个 MCP 协调者客户端。

    python examples/detective_panel/run_autopilot.py "国常会后A股是否开始构筑底部"
    python examples/detective_panel/run_autopilot.py "今日债市方向" --roles bond_macro,bond_technical,risk_manager

它做的事（全部自动，不需要手工配 sub agent）：

1. 切关键词、取新闻（`fetch_news.py`；`--no-fetch` / `--news` 可跳过）；
2. 进程内起 Hub + worker（项目角色都在）；
3. 按「发言顺序」给每个角色起一个 `mcp-server --coordinator`（stdio 子进程），
   每个 sub agent 自己 `panel__claim` 领角色——谁领到谁，由协调者按池顺序分配；
4. 每轮：每个 sub agent 先 `panel__read` 拿前文，再 `panel__speak` 发言（带 transcript），
   发言落圆桌（topic + seq），后面的席能看见前面的；
5. 拼 Markdown 报告（结论 / 各席发言 / 证据充分性）落盘 `out/`；
6. 打印一段可直接贴进 DSH 的提示词——同一流程交给 Harness 的 sub agent 也能复现。

无 `LLM_TOKEN` 时发言是「模拟·未配模型」，但**整条 MCP 链路、角色分配、发言顺序、
互相可见**都是真的；配了 Key 就是真模型在讨论。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
PANEL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from multi_agent.client import AgentRuntime          # noqa: E402
from multi_agent.mcp import MCPClient                # noqa: E402
from multi_agent.server import HubServer             # noqa: E402

from examples.detective_panel.project import install  # noqa: E402
from examples.detective_panel.run_once import _merge_news  # noqa: E402

OUT_DIR = PANEL_DIR / "out"

#: 默认发言顺序：先分析师（brief），再辩手（argue），经理最后（supervisor），质询收官
_ROLE_HINTS = ("analyst_", "bull_", "bear_", "supervisor", "challenger", "audit")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _split_keywords(sentence: str) -> List[str]:
    from examples.detective_panel.run_topic import split_keywords
    return split_keywords(sentence)


def _fetch_news(hours: float, pages: int) -> Tuple[str, Dict[str, Any], str]:
    """调 fetch_news.py；失败不编，返回空摘要并说明原因。"""
    cmd = [sys.executable, str(PANEL_DIR / "fetch_news.py"),
           "--hours", f"{hours:g}", "--pages", str(pages)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", {}, f"取数失败（{type(exc).__name__}），报告按「无新闻」写"
    if proc.returncode != 0:
        return "", {}, f"取数命令退出码 {proc.returncode}，报告按「无新闻」写"
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return "", {}, "取数 stdout 不是 JSON，报告按「无新闻」写"
    items = data.get("items") or []
    lines = []
    for it in items[:30]:
        title = str(it.get("title") or "").strip()
        when = str(it.get("published") or it.get("time") or "").strip()
        summary = str(it.get("summary") or it.get("digest") or "").strip()
        if title:
            lines.append(f"- {title}（{when}）" + (f" 摘要：{summary[:120]}" if summary else ""))
    note = f"命中 {len(items)} 条（窗口 {hours:g} 小时 / {pages} 页）"
    return "\n".join(lines), (data.get("meta") or {}), note


def _role_order(roles: List[Dict[str, Any]]) -> List[str]:
    """按「先分析、再辩论、经理最后」排发言顺序；只留会说人话的席位。"""
    def speakable(item: Dict[str, Any]) -> bool:
        # news/report/handoff/debate 这些不是「席位」：没有 brief/argue 就不该被领走
        return bool({"brief", "argue"} & set(item.get("actions") or []))

    def key(item: Dict[str, Any]) -> Tuple[int, str]:
        cap = str(item.get("capability") or "")
        actions = item.get("actions") or []
        if "brief" in actions:
            rank = 0
        elif cap.startswith("supervisor"):
            rank = 2
        elif cap.startswith(("audit", "challenger")):
            rank = 3
        else:
            rank = 1
        return (rank, cap)
    return [r["capability"] for r in sorted([r for r in roles if speakable(r)], key=key)]


def _spawn(name: str, url: str, token: str, pool: List[str], claim_db: str) -> MCPClient:
    cmd = [sys.executable, "-m", "multi_agent.cli", "mcp-server",
           "--hub", url, "--token", token, "--coordinator", "--name", name,
           "--coordinator-db", claim_db]
    for role in pool:
        cmd += ["--role", role]
    env = dict(os.environ)
    client = MCPClient(cmd, env=env, timeout=60)
    client.start()
    return client


def _payload(res: Any) -> Dict[str, Any]:
    return json.loads(res["content"][0]["text"])


def _fmt_transcript(items: List[Dict[str, Any]]) -> str:
    if not items:
        return ""
    blocks = []
    for it in items:
        blocks.append(f"【{it.get('role')}｜#{it.get('seq')}】\n{str(it.get('text') or '').strip()}")
    return "\n\n".join(blocks)


def _facts(text: str) -> int:
    """可核对事实条数：字段=数值 + 单位/日期。宁可少数，不虚报。

    字段名可以含数字（MA40、CN10Y、DR007），否则「MA40=135.542」会被漏掉。
    """
    return len(re.findall(
        r"[A-Za-z_\u4e00-\u9fa5][A-Za-z0-9_\u4e00-\u9fa5]{1,}\s*[:：=]\s*"
        r"[-+]?\d+(?:\.\d+)?\s*(?:%|bp|倍|元|点)?", text))


def _verdict_line(text: str) -> str:
    for line in (text or "").splitlines():
        if re.match(r"^\s*(裁决|立场|结论)\s*[:：]", line):
            return line.strip()
    first = (text or "").strip().splitlines()
    return first[0].strip() if first else ""


def _slug(sentence: str, limit: int = 20) -> str:
    keep = re.sub(r"[^\w\u4e00-\u9fa5]+", "", sentence)
    return (keep or "圆桌")[:limit]


def _report(topic: str, window: str, items: List[Dict[str, Any]],
            order: List[str]) -> str:
    by_role: Dict[str, str] = {}
    for it in items:
        by_role.setdefault(str(it.get("role")), []).append(str(it.get("text") or ""))
    supervisor = next((r for r in order if r.startswith("supervisor")), "")
    verdict = _verdict_line(by_role.get(supervisor, [""])[-1]) if supervisor else ""
    lines = [
        f"# {topic}",
        "",
        f"- 窗口：{window}",
        f"- 参与席：{len(order)} 个（自动领角色，发言 {len(items)} 条）",
        f"- 结论来源：{supervisor or '无经理席'}（未解析到裁决行时按首行）",
        "",
        "## 结论（先看这个）",
        "",
        f"- **裁决**：{verdict or '（经理席未给出可解析的裁决行）'}",
        f"- **发言覆盖**：{'、'.join(sorted({str(i.get('role')) for i in items}))}",
        "",
        "## 证据充分性",
        "",
        "| 席位 | 可核对事实 | 发言条数 |",
        "|---|---|---|",
    ]
    for role in order:
        texts = by_role.get(role)
        if texts is None:
            lines.append(f"| {role} | 未发言 | 0 |")
            continue
        lines.append(f"| {role} | {sum(_facts(t) for t in texts)} | {len(texts)} |")
    lines += ["", "## 各席发言", ""]
    for it in items:
        lines += [f"### {it.get('role')}（#{it.get('seq')}）", "", str(it.get("text") or "").strip(), ""]
    lines += ["## 说明", "",
              "- 本报告由 `run_autopilot.py` 自动生成：Hub + worker + 各 sub agent 的 MCP 协调者全自动。",
              "- 无 `LLM_TOKEN` 时发言为「模拟·未配模型」，链路真实、观点为空。", ""]
    return "\n".join(lines)


PROMPT = """\
在 DSH 里跑同一局（把 {{TOPIC}} 换成议题）：

1. 先用一条命令起 Hub + worker（后台常驻）：
   `LLM_TOKEN=... bash examples/detective_panel/start_panel.sh`
   它会把 Hub 地址打印出来（默认 http://127.0.0.1:8787）。
2. 给每个 sub agent 各起一个 MCP server，角色池写进 `--role`（可多个）：
   `python -m multi_agent.cli mcp-server --hub http://127.0.0.1:8787 --token <TOKEN> \\
      --coordinator --name agent-1 --role analyst_macro --role bull_policy --role bear_valuation --role supervisor`
   （每个 sub agent 一个进程；`PANEL_CLAIM_DB` 相同就共享角色分配）
3. 让每个 sub agent 依次：`panel__claim`（不写 capability 由协调者分配）→
   `panel__read`（拿前文）→ `panel__speak`（topic=《{{TOPIC}}》，把 transcript 传进去）→ `panel__state`。
4. 最后一个 sub agent 发言后，把圆桌读出来的各席发言按「结论 / 证据充分性 / 各席发言」拼报告。

要点：谁扮谁由协调者记录，不能抢占；发言仍由 Hub 上的 worker 执行。
"""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="一条命令跑完一局圆桌（自动起 MCP 协调者 + 多 sub agent）")
    ap.add_argument("sentence", nargs="+", help="一句话议题")
    ap.add_argument("--keywords", default="", help="手工关键词（逗号分隔）")
    ap.add_argument("--roles", default="", help="角色池（逗号分隔，按发言顺序）；不给就自动取项目里的讨论席")
    ap.add_argument("--turns", type=int, default=1, help="每个席位说几轮，默认 1")
    ap.add_argument("--hours", type=float, default=30, help="新闻回溯小时数，默认 30")
    ap.add_argument("--pages", type=int, default=3, help="新浪 7x24 翻几页，默认 3")
    ap.add_argument("--news", default="", help="直接给新闻正文（给了就不取数）")
    ap.add_argument("--no-fetch", action="store_true", help="不取数（报告按无新闻写）")
    ap.add_argument("--evidence", default=None, help="证据包 JSON（行情等自己算好后放这里）")
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    args = ap.parse_args(argv)

    topic = " ".join(args.sentence).strip()
    if not topic:
        ap.error("要给一句话议题")

    # 1) 新闻
    digest, meta, window = "", {}, "未取数"
    if args.news.strip():
        digest, window = args.news.strip(), "调用方粘贴"
    elif not args.no_fetch:
        digest, meta, window = _fetch_news(args.hours, args.pages)
        kw = args.keywords or ", ".join(_split_keywords(topic))
        print(f"[1/5] 取数：{window}；关键词：{kw}", file=sys.stderr)
    evidence: Dict[str, Any] = {}
    if args.evidence:
        try:
            loaded = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
            evidence = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as exc:
            print(f"证据包读不了（{exc}），忽略", file=sys.stderr)
    evidence = _merge_news(evidence, digest, meta=meta)

    # 2) Hub + worker
    token = os.environ.get("PANEL_TOKEN") or secrets.token_hex(12)
    claim_db = str(PANEL_DIR / "panel_autopilot_claims.db")
    for suffix in ("", "-journal"):
        try:
            Path(claim_db + suffix).unlink(missing_ok=True)
        except OSError:
            pass
    port = _free_port()
    srv = HubServer(host="127.0.0.1", port=port, db_path=str(PANEL_DIR / "panel_autopilot_hub.db"),
                    token=token)
    srv.start_background()
    project = install(instances=1)
    worker = AgentRuntime(srv.url, "autopilot-worker", project.manifests(),
                          token=token, concurrency=4, poll_wait=1)
    project.register(worker)
    worker.start()
    print(f"[2/5] Hub 已起：{srv.url}（worker 1 个）", file=sys.stderr)

    clients: List[MCPClient] = []
    try:
        # 3) 先起一个临时客户端看角色表，再按顺序给每个角色起 server
        probe = _spawn("probe", srv.url, token, [], claim_db)
        try:
            roster = _payload(probe.call_tool("panel__roster", {}))["result"]
        finally:
            probe.close()
        pool = [r.strip() for r in args.roles.split(",") if r.strip()] or _role_order(roster["roles"])
        if not pool:
            print("没有可发言的角色：项目没注册？", file=sys.stderr)
            return 2
        print(f"[3/5] 角色池（按发言顺序）：{', '.join(pool)}", file=sys.stderr)

        claimed: List[str] = []
        for i, _ in enumerate(pool, 1):
            client = _spawn(f"auto-{i}", srv.url, token, pool, claim_db)
            clients.append(client)
            got = _payload(client.call_tool("panel__claim", {}))["result"]["capability"]
            claimed.append(got)
            print(f"       sub agent {i} 领到：{got}", file=sys.stderr)

        # 4) 轮流发言：先读前文，再说
        for turn in range(1, max(1, args.turns) + 1):
            for client, role in zip(clients, claimed):
                seen = _payload(client.call_tool("panel__read", {"topic": topic}))["result"]
                transcript = _fmt_transcript(seen["items"])
                out = _payload(client.call_tool("panel__speak", {
                    "topic": topic, "evidence": evidence, "transcript": transcript,
                    "round": turn,
                }))
                if out["state"] != "succeeded":
                    print(f"      {role} 第 {turn} 轮失败：{out.get('error')}", file=sys.stderr)
                    continue
                print(f"       {role} 第 {turn} 轮发言 #{out['result']['seq']}", file=sys.stderr)
        final = _payload(clients[0].call_tool("panel__read", {"topic": topic}))["result"]
        items = final["items"]
        if not items:
            print("圆桌没有任何发言：全挂了", file=sys.stderr)
            return 3

        # 5) 报告
        stamp = time.strftime("%Y%m%d-%H%M")
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{stamp}-{_slug(topic)}.md"
        path.write_text(_report(topic, window, items, pool), encoding="utf-8")
        print(f"[4/5] 报告：{path}")
        print(f"[5/5] 发言 {len(items)} 条，席位 {len({i['role'] for i in items})} 个")
        print()
        print(PROMPT.replace("{{TOPIC}}", topic))
        return 0
    finally:
        for client in clients:
            try:
                client.close()
            except Exception:
                pass
        try:
            worker.stop()
        except Exception:
            pass
        try:
            srv.stop()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())