"""把"代码评审 + 项目测试"当成一个服务跑：plan 列组 → N 个 sub agent 并行审组 → 归并。

对象：任意仓库（默认拿本机的 ak-harness，审它"今天的提交"）。
形态：4 个 reviewer sub agent（各 1 条并发）+ 1 个 tester + 1 个 coordinator；
     并行度来自"多个 agent 抢任务"，不是单进程线程池。

    python examples/code_review/run_demo.py
    python examples/code_review/run_demo.py --repo /path/to/repo --since 7d
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
for _p in Path(__file__).resolve().parents:
    if (_p / "multi_agent" / "__init__.py").is_file():
        sys.path.insert(0, str(_p))
        break

from multi_agent.client import AgentRuntime              # noqa: E402
from multi_agent.coordinator import CoordinatorAgent    # noqa: E402
from multi_agent.server import HubServer                 # noqa: E402
from multi_agent.integrations import code_review         # noqa: E402
from multi_agent.integrations import repo_tests          # noqa: E402

TOKEN = "code-review-demo"
DEFAULT_REPO = str(Path("/home/work/dumate/5eaa88f7d2d5403f9ae855f5fcfd7f34/workspace/"
                        "ses_gffe5d720de734ffeodIW2mVgkN5ptO/ak-harness"))
MAX_PARALLEL = 8          # 并发上限；实际起几个 agent 由本次组数决定，不写死

PIPELINE: Dict[str, Any] = {
    "name": "code_review_service",
    "description": "变更集评审（组数由数据决定 → 并行审组 → 归并）+ 项目自带测试",
    "steps": [
        {"name": "review", "capability": "reviewer", "action": "review_group",
         "foreach": {"from": "${params.groups}", "as": "group", "max": 20},
         "params": {"repo_root": "${params.repo_root}", "mode": "${group.mode}",
                    "base": "${group.base}", "head": "${group.head}",
                    "since": "${group.since}",
                    "include_workspace": "${group.include_workspace}",
                    "snapshot_hash": "${group.snapshot_hash}",
                    "files": "${group.files}", "group_id": "${group.id}"},
         "timeout_s": 300},
        {"name": "review_merge", "capability": "reviewer", "action": "merge",
         "params": {"groups": "${steps.review.result}",
                    "plan": {"ok": True, "groups": "${params.groups}"}},
         "depends_on": ["review"], "timeout_s": 120},
        {"name": "tests", "capability": "tester", "action": "run",
         "params": {"repo_root": "${params.repo_root}",
                    "timeout_s": "${params.test_timeout}"},
         "timeout_s": 400},
    ],
}


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--since", default="today")
    ap.add_argument("--test-timeout", type=float, default=240.0)
    ap.add_argument("--max-parallel", type=int, default=MAX_PARALLEL,
                    help="并发上限（默认 8）；真正起几个 sub agent = min(组数, 上限)")
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    if not repo.is_dir():
        print(f"仓库不存在：{repo}")
        return 2

    # ── 先算拓扑：组数由本次变更集决定，agent 数跟着组数走（不是固定值）
    plan = code_review.plan_review({"repo_root": str(repo), "since": args.since})
    groups = plan.get("groups") or []
    n_agents = max(1, min(len(groups) or 1, args.max_parallel))
    print(f"计划：{len(groups)} 组 / {plan.get('stats', {}).get('reviewed', 0)} 文件 → "
          f"起 {n_agents} 个 reviewer sub agent（上限 {args.max_parallel}）")

    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    runtimes = []
    try:
        # 按 n_agents 动态起：每个只 1 条并发，并行来自"多 agent"
        for i in range(1, n_agents + 1):
            rt = AgentRuntime(srv.url, f"reviewer-{i}",
                              [{"name": "reviewer",
                                "actions": ["plan", "review_group", "merge"]}],
                              token=TOKEN, concurrency=1, poll_wait=0.2)
            name = f"reviewer-{i}"

            def handler(p, c, _n=name):
                out = code_review.review_group(p, c)
                out["by"] = _n                    # 记录"这一组是谁审的"
                return out

            rt.add_handler("reviewer", "review_group", handler)
            rt.add_handler("reviewer", "plan",
                           lambda p, c, _n=name: {**code_review.plan_review(p, c), "by": _n})
            rt.add_handler("reviewer", "merge",
                           lambda p, c, _n=name: {**code_review.merge_review(p, c), "by": _n})
            rt.start()
            runtimes.append(rt)

        # 测试执行者
        rt_t = AgentRuntime(srv.url, "tester",
                            [{"name": "tester", "actions": ["run"]}],
                            token=TOKEN, concurrency=1, poll_wait=0.2)
        repo_tests.register(rt_t)
        rt_t.start()
        runtimes.append(rt_t)

        # 协调者
        coord = CoordinatorAgent(srv.url, token=TOKEN)
        rt_c = AgentRuntime(srv.url, "coord",
                            [{"name": "coordinator",
                              "actions": ["start", "status", "runs", "resume"]}],
                            token=TOKEN, concurrency=1, poll_wait=0.2)
        coord.attach(rt_c)
        rt_c.start()
        runtimes.append(rt_c)

        params = {"repo_root": str(repo), "since": args.since,
                  "test_timeout": args.test_timeout, "groups": groups}
        t0 = time.time()
        rec = coord.coord.start(PIPELINE, params)
        snap = coord.coord.wait(rec["run_id"], timeout=600)
        wall = time.time() - t0
    finally:
        for rt in runtimes:
            try:
                rt.stop()
            except Exception:                     # noqa: BLE001
                pass
        srv.stop()

    print(f"\nrun {snap['run_id']} → {snap['state']}  （总耗时 {wall:.2f}s）\n")
    for name, st in snap["steps"].items():
        print(f"  {name:<13} {st.get('state'):<10} {st.get('error') or ''}")

    print(f"\n评审计划：{len(groups)} 组，{plan.get('stats', {}).get('reviewed', 0)} 个文件；"
          f"topology={plan.get('topology')}；实际起 {n_agents} 个 agent")
    if plan.get("commits"):
        print("时间窗内提交：" + "、".join(c["short"] for c in plan["commits"][:8]))

    items = (snap["steps"].get("review") or {}).get("result") or []
    if isinstance(items, list):
        print("\n每组的执行者（证明分给了不同 sub agent）：")
        bys, elapsed_sum = set(), 0.0
        for it in items:
            # foreach 的 step result 是"每组回执"的列表；兼容 detail 形态（带 result 键）
            r = (it.get("result") if isinstance(it, dict) and "result" in it else it) or {}
            by = r.get("by") or "-"
            bys.add(by)
            el = (r.get("stats") or {}).get("elapsed_s") or 0
            elapsed_sum += el
            print(f"  {it.get('index')}  {str(r.get('files'))[:60]:<62} by={by:<12} {el:.2f}s")
        print(f"\n并行证据：{len(items)} 个组用到 {len(bys)} 个 sub agent：{sorted(bys)}；"
              f"各组耗时合计 {elapsed_sum:.2f}s，总墙钟 {wall:.2f}s（含测试）")

    merged = (snap["steps"].get("review_merge") or {}).get("result") or {}
    print(f"\n归并：verdict={merged.get('verdict')}  counts={merged.get('counts')}  "
          f"groups={merged.get('groups')}")
    for f in (merged.get("findings") or [])[:12]:
        print(f"  {f.get('where'):<40} {f.get('severity'):<5} {f.get('code'):<18} {f.get('message')}")

    tests = (snap["steps"].get("tests") or {}).get("result") or {}
    print(f"\n项目测试：ok={tests.get('ok')}  passed={tests.get('passed')}  "
          f"failed={tests.get('failed')}  errors={tests.get('errors')}  "
          f"{tests.get('duration_s')}s  cmd={' '.join(tests.get('cmd') or [])}")
    tail = (tests.get("tail") or "").strip().splitlines()
    for line in tail[-6:]:
        print(f"  | {line}")
    return 0 if snap["state"] in ("succeeded", "degraded") else 1


if __name__ == "__main__":
    raise SystemExit(main())
