"""发布前测试（capability=`tester`，action=`release`）—— 全项目跑一遍，出一份测试报告。

和"每次提交都测"的分工
----------------------
    提交时   ：只跑评审（reviewer/review，0 token、秒级），不跑全量测试
    发布前   ：tester/release —— 全项目测试 + 分片并行 + 汇总报告（md/html）

三段式（与 reviewer 同构，拓扑由数据决定）
    plan    扫出测试文件 → 切片（每片若干文件）
    run     每片一次 pytest，返回通过/失败/耗时
    report  合并各片 → 写报告 + 返回结构化汇总

只做确定性的事：不改测试、不联网、不调模型。
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_PASSED = re.compile(r"(\d+) passed")
_FAILED = re.compile(r"(\d+) failed")
_ERRORS = re.compile(r"(\d+) errors?")
_SKIPPED = re.compile(r"(\d+) skipped")
_DURATION = re.compile(r"in ([\d.]+)s")
_FAIL_LINE = re.compile(r"^(FAILED|ERROR)\s+(\S+)(?:\s+-\s+(.*))?$")

SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", "dist", "build", ".tox"}

#: 触发阶段：同一套能力，不同时机用不同预算与判定口径。
#: 阶段只决定"片数/超时/是否允许空仓"，能力本身不变——所以应用和 DAG 都复用这张表。
STAGES: Dict[str, Dict[str, Any]] = {
    "pre_push": {"shards": 2, "timeout_s": 300, "strict": False,
                 "note": "推送前快跑：片少、超时短；没测到用例只提示不拦"},
    "release": {"shards": 4, "timeout_s": 900, "strict": True,
                "note": "上线/发布：全量跑一遍，必须有测试且全部通过"},
    "nightly": {"shards": 8, "timeout_s": 1800, "strict": True,
                "note": "夜间全量：片多、超时宽，慢用例也跑"},
}
DEFAULT_STAGE = "release"


def resolve_stage(name: Optional[str]) -> Dict[str, Any]:
    """把阶段名解析成策略；未知阶段返回 unknown=True，由调用方决定怎么处理。"""
    key = str(name or DEFAULT_STAGE).strip().lower()
    policy = STAGES.get(key)
    if policy is None:
        return {"name": key, "unknown": True}
    return {"name": key, **policy}


def find_tests(root: Path, patterns: Sequence[str] = ("test_*.py", "*_test.py")) -> List[str]:
    """找测试文件（相对路径）；跳过依赖目录与测试数据目录。"""
    out: List[str] = []
    for p in root.rglob("*.py"):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if any(p.match(pat) for pat in patterns):
            out.append(str(p.relative_to(root)))
    return sorted(out)


def _parse(output: str) -> Dict[str, Any]:
    def num(rx: re.Pattern) -> int:
        m = rx.search(output)
        return int(m.group(1)) if m else 0
    dur = _DURATION.search(output)
    fails = []
    for line in output.splitlines():
        m = _FAIL_LINE.match(line.strip())
        if m:
            fails.append({"kind": m.group(1), "test": m.group(2),
                          "reason": (m.group(3) or "")[:200]})
    return {"passed": num(_PASSED), "failed": num(_FAILED), "errors": num(_ERRORS),
            "skipped": num(_SKIPPED),
            "duration_s": float(dur.group(1)) if dur else 0.0,
            "failures": fails}


def plan(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """params：repo_root、stage（触发阶段）、shards（目标片数，默认取阶段策略）、patterns"""
    policy = resolve_stage(params.get("stage"))
    if policy.get("unknown"):
        return {"ok": False, "action": "plan", "shards": [],
                "error": f"unknown_stage:{policy['name']}"}
    root = Path(params.get("repo_root") or "")
    if not root.is_dir():
        return {"ok": False, "action": "plan", "shards": [], "error": "no_repo_root",
                "stage": policy["name"], "policy": policy}
    tests = find_tests(root, params.get("patterns") or ("test_*.py", "*_test.py"))
    if not tests:
        return {"ok": True, "action": "plan", "shards": [], "tests": 0,
                "stage": policy["name"], "policy": policy,
                "notes": ["没有找到测试文件"]}
    n = max(1, min(int(params.get("shards") or policy.get("shards") or 4), len(tests)))
    size = math.ceil(len(tests) / n)
    shards = [{"id": f"s{i+1}", "files": tests[i * size:(i + 1) * size]}
              for i in range(n) if tests[i * size:(i + 1) * size]]
    return {"ok": True, "action": "plan", "tests": len(tests), "shards": shards,
            "stage": policy["name"], "policy": policy,
            "topology": {"shards": len(shards), "merge": "separate_step",
                         "max_parallel": len(shards)},
            "notes": []}


def run_shard(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
              ) -> Dict[str, Any]:
    """params：repo_root、files（该片的测试文件）、timeout_s、extra_args"""
    root = Path(params.get("repo_root") or "")
    files = params.get("files") or []
    if not root.is_dir() or not files:
        return {"ok": False, "error": "no_repo_root_or_files", "files": files}
    cmd = [sys.executable, "-m", "pytest", *files, "-q", "--no-header", "-p", "no:cacheprovider"]
    cmd += list(params.get("extra_args") or [])
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                              timeout=float(params.get("timeout_s") or 900))
        out = (proc.stdout or "") + (proc.stderr or "")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        return {"ok": False, "shard": params.get("shard_id"), "files": files,
                "error": f"timeout {params.get('timeout_s')}s", "duration_s": round(time.time() - t0, 2),
                "passed": 0, "failed": 0, "errors": 1, "skipped": 0, "failures": []}
    stats = _parse(out)
    return {"ok": code == 0, "shard": params.get("shard_id"), "files": files,
            "code": code, "cmd": cmd, "tail": out[-3000:], **stats,
            "duration_s": round(stats["duration_s"] or (time.time() - t0), 2)}


def report(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
           ) -> Dict[str, Any]:
    """params：repo、shards（各片回执列表）、out_dir、title、stage、tests_found"""
    policy = resolve_stage(params.get("stage"))
    if policy.get("unknown"):
        return {"ok": False, "action": "report", "error": f"unknown_stage:{policy['name']}"}
    shards = params.get("shards") or []
    rows = []
    for s in shards:
        r = s.get("result") if isinstance(s, dict) and "result" in s else s
        if isinstance(r, dict) and r.get("files"):
            rows.append(r)
    passed = sum(r.get("passed", 0) for r in rows)
    failed = sum(r.get("failed", 0) for r in rows)
    errors = sum(r.get("errors", 0) for r in rows)
    skipped = sum(r.get("skipped", 0) for r in rows)
    duration = round(sum(r.get("duration_s", 0) for r in rows), 2)
    failures = [f for r in rows for f in (r.get("failures") or [])]
    if not rows:                      # 没跑任何一片：上线阶段等于"没验证"，不能算过
        ok = not policy.get("strict")
        verdict = "empty"
    else:
        ok = failed == 0 and errors == 0 and all(r.get("ok") for r in rows)
        verdict = "pass" if ok else "fail"

    out_dir = Path(params.get("out_dir") or ".")
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = params.get("repo") or params.get("repo_root") or ""
    title = params.get("title") or "发布前测试报告"

    md = [f"# {title}", "",
          f"- 仓库：`{repo}`",
          f"- 触发阶段：`{policy['name']}`（{policy.get('note', '')}）",
          f"- 结论：**{'通过' if ok else ('未找到测试' if verdict == 'empty' else '未通过')}**",
          f"- 用例：{passed} passed / {failed} failed / {errors} errors / {skipped} skipped",
          f"- 分片：{len(rows)} 片，耗时合计 {duration}s", "",
          "## 分片明细", "", "| 分片 | 文件 | passed | failed | errors | 耗时 | 结论 |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r.get('shard')} | {len(r.get('files') or [])} | {r.get('passed',0)} | "
                  f"{r.get('failed',0)} | {r.get('errors',0)} | {r.get('duration_s',0)}s | "
                  f"{'ok' if r.get('ok') else 'fail'} |")
    if failures:
        md += ["", "## 失败用例", ""]
        for f in failures[:50]:
            md.append(f"- `{f['test']}`（{f['kind']}）{f['reason']}")
    md_text = "\n".join(md) + "\n"

    html_rows = "".join(
        f"<tr><td>{r.get('shard')}</td><td>{len(r.get('files') or [])}</td>"
        f"<td>{r.get('passed',0)}</td><td>{r.get('failed',0)}</td><td>{r.get('errors',0)}</td>"
        f"<td>{r.get('duration_s',0)}s</td>"
        f"<td class=\"{'ok' if r.get('ok') else 'bad'}\">{'ok' if r.get('ok') else 'fail'}</td></tr>"
        for r in rows)
    html = f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<title>{title}</title>
<style>body{{font:14px/1.6 -apple-system,Segoe UI,sans-serif;margin:32px;color:#222}}
h1{{font-size:20px}} table{{border-collapse:collapse;margin-top:12px}}
td,th{{border:1px solid #ddd;padding:6px 10px}} .ok{{color:#0a7}} .bad{{color:#c00;font-weight:600}}
.summary{{margin:8px 0 16px}} code{{background:#f4f4f4;padding:1px 4px;border-radius:3px}}</style>
<h1>{title}</h1>
<div class="summary">结论：<b class="{'ok' if ok else 'bad'}">{'通过' if ok else '未通过'}</b>　
用例 {passed} passed / {failed} failed / {errors} errors / {skipped} skipped　
分片 {len(rows)}，耗时合计 {duration}s</div>
<div>仓库：<code>{repo}</code></div>
<table><thead><tr><th>分片</th><th>文件</th><th>passed</th><th>failed</th><th>errors</th>
<th>耗时</th><th>结论</th></tr></thead><tbody>{html_rows}</tbody></table>
{'<h2>失败用例</h2><ul>' + ''.join(f"<li><code>{f['test']}</code>（{f['kind']}）{f['reason']}</li>" for f in failures[:50]) + '</ul>' if failures else ''}
</html>"""

    md_path = out_dir / "release_test_report.md"
    html_path = out_dir / "release_test_report.html"
    summary_path = out_dir / "release_test_summary.json"
    md_path.write_text(md_text, encoding="utf-8")
    html_path.write_text(html, encoding="utf-8")
    summary = {"ok": ok, "verdict": verdict, "stage": policy["name"],
               "passed": passed, "failed": failed,
               "errors": errors, "skipped": skipped, "duration_s": duration,
               "shards": len(rows), "failures": failures,
               "report_md": str(md_path), "report_html": str(html_path)}
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "action": "report", **summary, "summary_json": str(summary_path),
            "markdown": md_text[:1500]}


def policy(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """params：stage（可选）→ 返回触发阶段表与当前阶段的预算/判定口径。"""
    cur = resolve_stage(params.get("stage"))
    return {"ok": True, "action": "policy", "stage": cur.get("name"),
            "current": cur, "stages": STAGES, "default": DEFAULT_STAGE,
            "unknown": bool(cur.get("unknown"))}


RELEASE_ACTIONS: Tuple[str, ...] = ("plan", "run_shard", "report", "policy")


def register(runtime: Any, capability: str = "tester") -> None:
    for action in RELEASE_ACTIONS:
        runtime.add_handler(capability, action,
                            (lambda a: (lambda p, c: run_action(a, p, c)))(action))


def run_action(action: str, params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
               ) -> Dict[str, Any]:
    if action == "plan":
        return plan(params, ctx)
    if action in ("run", "run_shard"):
        return run_shard(params, ctx)
    if action == "report":
        return report(params, ctx)
    if action == "policy":
        return policy(params, ctx)
    raise ValueError(f"tester/release 不支持的动作：{action}")