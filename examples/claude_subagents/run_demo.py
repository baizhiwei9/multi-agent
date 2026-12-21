"""Claude Code subagent 适配示例：一个 lead 角色扇出到 reviewer / tester 子代理。

默认只打印将要生成的 subagent 定义和 Hub 角色清单，不调用模型：
    python examples/claude_subagents/run_demo.py
生成 .claude/agents 文件：
    python examples/claude_subagents/run_demo.py --install --out .claude/agents
真跑一次（会启动 Claude Code headless 子代理，需要本机有 claude CLI）：
    python examples/claude_subagents/run_demo.py --run --repo /path/to/repo
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

for _p in Path(__file__).resolve().parents:
    if (_p / "multi_agent" / "__init__.py").is_file():
        sys.path.insert(0, str(_p))
        break

from multi_agent.integrations import claude_subagents as cs   # noqa: E402

ROLES = [
    {"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"],
     "description": "评审员：只审本次变更集"},
    {"name": "tester", "actions": ["run"],
     "description": "测试执行官：运行项目自带测试"},
]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true", help="写入 .claude/agents/*.md")
    ap.add_argument("--out", default=".claude/agents")
    ap.add_argument("--run", action="store_true", help="真调用 Claude Code subagent")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--since", default="today")
    ap.add_argument("--test-cmd", default="python -m pytest -q")
    ap.add_argument("--model", default=None)
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    defs = cs.code_review_definitions(model=args.model)
    bridge = cs.SubagentBridge(
        ROLES, definitions=defs,
        lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]})

    if args.install:
        res = cs.write_agent_files(defs, args.out, overwrite=False)
        print(json.dumps(res, ensure_ascii=False, indent=2))

    if not args.run:
        print("Claude Code subagents:")
        for d in defs:
            print(f"  {d.name:<14} ← {','.join(d.capabilities)}  ({', '.join(d.actions)})")
        print("Hub manifests:")
        print(json.dumps(bridge.manifests(), ensure_ascii=False, indent=2))
        print("加 --install 写 .claude/agents；加 --run --repo <dir> 真调用子代理。")
        return 0

    if not repo.is_dir():
        print(f"仓库不存在：{repo}")
        return 2
    runner = cs.ClaudeSubagentRunner(
        defs, cwd=str(repo), allowed_tools=cs.CODE_REVIEW_TOOLS,
        permission_mode="dontAsk")
    bridge = cs.SubagentBridge(
        ROLES, definitions=defs, runner=runner,
        lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]})
    out = bridge.handlers()["code-lead"]["delegate"]({
        "tasks": [
            {"capability": "reviewer", "action": "plan",
             "params": {"repo_root": str(repo), "since": args.since}},
            {"capability": "tester", "action": "run",
             "params": {"repo_root": str(repo), "cmd": args.test_cmd}},
        ],
        "max_workers": 2,
    }, {})
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
