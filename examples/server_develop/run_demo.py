"""Server Develop 端到端示例：需求 → 开发 → 代码评审 + 发布前测试 → 打回循环 → 发布包。

默认用 `fixture/ticket.json` 的示例补丁（离线、0 token），真实走 code-review 与
test-gate；加 `--dsh` 则交给 DSH harness 会话开发（需要本机 dsh 与可用模型）。

    python examples/server_develop/run_demo.py
    python examples/server_develop/run_demo.py --dsh --requirement "给封禁接口加鉴权"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
for _p in Path(__file__).resolve().parents:
    if (_p / "multi_agent" / "__init__.py").is_file():
        if str(_p) in sys.path:
            sys.path.remove(str(_p))
        sys.path.insert(0, str(_p))
        break

from multi_agent.integrations.server_develop import run_server_develop  # noqa: E402

EXAMPLE_DIR = Path(__file__).resolve().parent
FIXTURE = EXAMPLE_DIR / "fixture"


def load_ticket() -> Dict[str, Any]:
    return json.loads((FIXTURE / "ticket.json").read_text(encoding="utf-8"))


def run(out_dir: Optional[str] = None, *, use_dsh: bool = False,
        requirement: Optional[str] = None) -> Dict[str, Any]:
    ticket = load_ticket()
    requirement = requirement or str(ticket.get("requirement") or "")
    return run_server_develop(
        requirement=requirement,
        source_repo=str(FIXTURE / "repo"),
        out_dir=out_dir or str(EXAMPLE_DIR / "out" / "server_develop"),
        max_rounds=3,
        stage="release",
        demo_edits=None if use_dsh else ticket.get("edits"),
        ticket_id=str(ticket.get("ticket_id") or "sd-1001"),
    )


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Server Develop 端到端示例")
    ap.add_argument("--out", default=None, help="输出目录（默认 examples/server_develop/out）")
    ap.add_argument("--dsh", action="store_true",
                    help="用真实 DSH harness 会话开发（默认用示例补丁，离线）")
    ap.add_argument("--requirement", default=None, help="覆盖示例需求")
    args = ap.parse_args(argv)
    result = run(args.out, use_dsh=args.dsh, requirement=args.requirement)
    print(f"status={result.get('status')} ok={result.get('ok')}")
    for r in result.get("rounds") or []:
        dev = (r.get("dev") or {})
        review = (r.get("review") or {})
        test = (r.get("test") or {})
        print(f"  第 {r.get('round')} 轮: 开发={dev.get('ok')} "
              f"review={review.get('verdict')} test={test.get('verdict')} "
              f"passed={r.get('passed')}")
    if result.get("error"):
        print("错误:", result.get("error"))
    release = result.get("release") or {}
    if release.get("ok"):
        print("发布包:", release.get("path"))
        print("报告:", release.get("report"))
        if release.get("archive"):
            print("压缩包:", release.get("archive"))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
