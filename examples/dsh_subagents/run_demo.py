"""DeepSeek Harness subagent 适配示例：一个 lead 角色扇出到 reviewer / tester。

默认只打印定义和 Hub 角色清单，不调用模型：
    python examples/dsh_subagents/run_demo.py
真跑一次（会启动 dsh --profile sdk 子代理，需要本机 DSH CLI）：
    python examples/dsh_subagents/run_demo.py --run --repo /path/to/repo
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

from multi_agent.integrations import dsh_subagents as ds   # noqa: E402

ROLES = [
    {"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"],
     "description": "评审员：只审本次变更集"},
    {"name": "tester", "actions": ["run"],
     "description": "测试执行官：运行项目自带测试"},
]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true", help="真调用 DSH SDK 子代理")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--since", default="today")
    ap.add_argument("--test-cmd", default="python -m pytest -q")
    ap.add_argument("--provider", default="deepseek-official")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--permission-mode", default=None)
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    defs = ds.code_review_definitions(model=args.model)

    if not args.run:
        bridge = ds.DSHSubagentBridge(
            ROLES, definitions=defs,
            lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]})
        print("DSH subagents:")
        for d in defs:
            print(f"  {d.name:<14} ← {','.join(d.capabilities)}  "
                  f"({', '.join(d.actions)})")
        print("Hub manifests:")
        print(json.dumps(bridge.manifests(), ensure_ascii=False, indent=2))
        print("加 --run --repo <dir> 真调用子代理。")
        return 0

    if not repo.is_dir():
        print(f"仓库不存在：{repo}")
        return 2
    runner_kwargs = {"cwd": str(repo), "provider": args.provider,
                     "model": args.model}
    if args.permission_mode:
        runner_kwargs["permission_mode"] = args.permission_mode
    bridge = ds.DSHSubagentBridge(
        ROLES, definitions=defs, cwd=str(repo),
        runner_kwargs=runner_kwargs,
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
