"""发布前测试（capability=`tester`，action=`plan|run_shard|report|policy`）—— 全项目跑一遍，出一份测试报告。

和"每次提交都测"的分工
----------------------
    提交时   ：只跑评审（reviewer/review，0 token、秒级），不跑全量测试
    发布前   ：tester/release_test —— 全项目测试 + 分片并行（CLI 线程池并发跑片）+ 汇总报告（md/html）

三段式（与 reviewer 同构，拓扑由数据决定）
    plan    扫出测试文件 → 切片（每片若干文件）
    run     每片一次 pytest，返回通过/失败/耗时
    report  合并各片 → 写报告 + 返回结构化汇总

项目规则（谁的口径谁写）
    <repo>/release.gate.json —— 测试文件匹配、额外 pytest 参数、阶段覆盖（片数/超时/严格度）；
    没有就全走框架默认。游戏服、金融、web 各写各的，互不借用；框架只提供引擎与默认阶段。

只做确定性的事：不改测试、不联网、不调模型。
"""
from __future__ import annotations

import html as _html
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .sandbox import Sandbox, SandboxError, no_isolation_info, sandbox_config

_PASSED = re.compile(r"(\d+) passed")
_FAILED = re.compile(r"(\d+) failed")
_ERRORS = re.compile(r"(\d+) errors?")
_SKIPPED = re.compile(r"(\d+) skipped")
_DURATION = re.compile(r"in ([\d.]+)s")
_FAIL_LINE = re.compile(r"^(FAILED|ERROR)\s+(\S+)(?:\s+-\s+(.*))?$")

SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", "dist", "build", ".tox"}
MAX_SHARDS = 8
DEFAULT_CONCURRENCY = 4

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

#: 每个子项目自己的发布规则（放仓库里、随代码走）：`<repo>/release.gate.json`。
#: 框架只给通用默认；测试口径/片数/阶段/额外参数由项目自己声明，互不借用。
RULES_FILE = "release.gate.json"
_STAGE_KEYS = {"shards", "timeout_s", "strict", "note"}


def _str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _positive_num(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value > 0)


def load_rules(root: Optional[Path]) -> Dict[str, Any]:
    """读项目自己的发布规则；没有就是通用默认（source=None）。

    规则文件形状（都可省）：
        {"patterns": ["test_*.py"], "extra_args": ["-x"],
         "stages": {"release": {"shards": 6, "timeout_s": 1200,
                                "strict": true, "note": "游戏服：含回放/容量"}}}
    规则文件写坏了直接报错（`error`），不静默退回默认——闸门不能靠猜。
    """
    base: Dict[str, Any] = {"source": None, "patterns": None, "extra_args": [],
                            "stages": {}, "sandbox": {}, "error": None}
    if root is None:
        return base
    path = Path(root) / RULES_FILE
    if not path.is_file():
        return base
    base["source"] = str(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        base["error"] = f"invalid {RULES_FILE}: {exc}"
        return base
    if not isinstance(data, dict):
        base["error"] = f"{RULES_FILE} 必须是对象"
        return base
    errors: List[str] = []
    if "patterns" in data:
        if not _str_list(data["patterns"]):
            errors.append("patterns 必须是字符串列表")
        else:
            base["patterns"] = list(data["patterns"])
    if "extra_args" in data:
        if not _str_list(data["extra_args"]):
            errors.append("extra_args 必须是字符串列表")
        else:
            base["extra_args"] = list(data["extra_args"])
    if "stages" in data:
        stages = data["stages"]
        if not isinstance(stages, dict):
            errors.append("stages 必须是对象")
        else:
            for raw_name, ov in stages.items():
                name = str(raw_name).strip().lower()
                if not name:
                    errors.append("stages 的阶段名不能为空")
                    continue
                if not isinstance(ov, dict):
                    errors.append(f"stages.{name} 必须是对象")
                    continue
                unknown = sorted(set(ov) - _STAGE_KEYS)
                if unknown:
                    errors.append(f"stages.{name} 含未知字段：{', '.join(unknown)}")
                    continue
                if "shards" in ov and not (
                        _positive_int(ov["shards"]) and ov["shards"] <= MAX_SHARDS):
                    errors.append(f"stages.{name}.shards 必须是 1..{MAX_SHARDS} 的整数")
                if "timeout_s" in ov and not _positive_num(ov["timeout_s"]):
                    errors.append(f"stages.{name}.timeout_s 必须是正数")
                if "strict" in ov and not isinstance(ov["strict"], bool):
                    errors.append(f"stages.{name}.strict 必须是布尔值")
                if "note" in ov and not isinstance(ov["note"], str):
                    errors.append(f"stages.{name}.note 必须是字符串")
                if not errors:
                    base["stages"][name] = dict(ov)
    if "sandbox" in data:
        sb = data["sandbox"]
        if not isinstance(sb, dict):
            errors.append("sandbox 必须是对象")
        else:
            unknown = sorted(set(sb) - {
                "enabled", "copy", "env", "backend", "allow_degraded", "network"})
            if unknown:
                errors.append(f"sandbox 含未知字段：{', '.join(unknown)}")
            else:
                if "enabled" in sb and not isinstance(sb["enabled"], bool):
                    errors.append("sandbox.enabled 必须是布尔值")
                if "copy" in sb and sb["copy"] not in ("auto", "copy"):
                    errors.append("sandbox.copy 只能是 auto 或 copy")
                if "backend" in sb and sb["backend"] not in (
                        "auto", "bwrap", "worktree", "copy"):
                    errors.append(
                        "sandbox.backend 只能是 auto/bwrap/worktree/copy（容器后端未实现）")
                if "allow_degraded" in sb and not isinstance(sb["allow_degraded"], bool):
                    errors.append("sandbox.allow_degraded 必须是布尔值")
                if "network" in sb and not isinstance(sb["network"], bool):
                    errors.append("sandbox.network 必须是布尔值")
                if "env" in sb and not (
                        isinstance(sb["env"], dict)
                        and all(isinstance(k, str) and isinstance(v, str)
                                for k, v in sb["env"].items())):
                    errors.append("sandbox.env 必须是字符串到字符串的映射")
                if not errors:
                    base["sandbox"] = dict(sb)
    if errors:
        base["error"] = f"invalid {RULES_FILE}: " + "; ".join(errors)
        base["stages"] = {}
    base["raw"] = data
    return base


def resolve_stage(name: Optional[str], rules: Optional[Dict[str, Any]] = None
                  ) -> Dict[str, Any]:
    """把阶段名解析成策略：项目规则覆盖/扩展框架默认；未知阶段返回 unknown=True。"""
    key = str(name or DEFAULT_STAGE).strip().lower()
    policy = dict(STAGES.get(key) or {})
    override = ((rules or {}).get("stages") or {}).get(key) or {}
    if not policy and not override:
        return {"name": key, "unknown": True}
    policy.update(override)
    return {"name": key, **policy}


def find_tests(root: Path, patterns: Sequence[str] = ("test_*.py", "*_test.py")) -> List[str]:
    """找测试文件（相对路径）；跳过依赖目录与测试数据目录。"""
    out: List[str] = []
    for p in root.rglob("*.py"):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if any(p.match(pat) or rel.match(pat) for pat in patterns):
            out.append(str(rel))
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
    root = Path(params.get("repo_root") or "")
    rules = load_rules(root if root.is_dir() else None)
    if rules.get("error"):
        return {"ok": False, "action": "plan", "shards": [], "error": rules["error"]}
    policy = resolve_stage(params.get("stage"), rules)
    if policy.get("unknown"):
        return {"ok": False, "action": "plan", "shards": [],
                "error": f"unknown_stage:{policy['name']}"}
    if not root.is_dir():
        return {"ok": False, "action": "plan", "shards": [], "error": "no_repo_root",
                "stage": policy["name"], "policy": policy}
    raw_patterns = params.get("patterns")
    if raw_patterns is not None and not _str_list(raw_patterns):
        return {"ok": False, "action": "plan", "shards": [], "error": "bad_patterns"}
    patterns = (raw_patterns if raw_patterns is not None
                else rules.get("patterns") or ("test_*.py", "*_test.py"))
    tests = find_tests(root, patterns)
    if not tests:
        return {"ok": True, "action": "plan", "shards": [], "tests": 0,
                "stage": policy["name"], "policy": policy,
                "rules": {"source": rules.get("source"),
                          "extra_args": rules.get("extra_args") or []},
                "topology": {"shards": 0, "merge": "separate_step", "max_parallel": 0},
                "notes": ["没有找到测试文件"]}
    raw_shards = params.get("shards")
    if raw_shards in (None, ""):
        target = _count_int(policy.get("shards") or 4)
    elif _positive_int(raw_shards):
        target = int(raw_shards)
    else:
        return {"ok": False, "action": "plan", "shards": [], "error": "bad_shards"}
    if target > MAX_SHARDS:
        return {"ok": False, "action": "plan", "shards": [],
                "error": f"too_many_shards:{target}>{MAX_SHARDS}"}
    n = max(1, min(target, len(tests)))
    # 均分到 n 片（不能只按 ceil 切：8 个文件切 6 片会只剩 4 片）
    base, rem = divmod(len(tests), n)
    shards, start = [], 0
    for i in range(n):
        cnt = base + (1 if i < rem else 0)
        if cnt:
            shards.append({"id": f"s{i+1}", "files": tests[start:start + cnt]})
        start += cnt
    return {"ok": True, "action": "plan", "tests": len(tests), "shards": shards,
            "stage": policy["name"], "policy": policy,
            "rules": {"source": rules.get("source"),
                      "extra_args": rules.get("extra_args") or []},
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
    if not isinstance(files, (list, tuple)) or not all(
            isinstance(x, str) and x.strip() for x in files):
        return {"ok": False, "error": "bad_files", "files": files}
    root_res = root.resolve()
    clean_files: List[str] = []
    for item in files:
        rel = Path(item)
        if rel.is_absolute():
            return {"ok": False, "error": "path_outside_repo", "files": list(files)}
        if any(part.startswith("-") for part in rel.parts):
            # pytest 会把以 - 开头的参数当选项（如 -k/-p/--override-ini）
            return {"ok": False, "error": "bad_files", "files": list(files)}
        target = (root_res / rel).resolve()
        if target != root_res and root_res not in target.parents:
            return {"ok": False, "error": "path_outside_repo", "files": list(files)}
        clean_files.append(str(rel))
    extra_args = params.get("extra_args") or []
    if not isinstance(extra_args, (list, tuple)) or not all(
            isinstance(x, str) for x in extra_args):
        return {"ok": False, "error": "bad_extra_args", "files": clean_files}
    try:
        timeout = float(params.get("timeout_s") or 900)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_timeout", "files": clean_files}
    if timeout <= 0:
        return {"ok": False, "error": "bad_timeout", "files": clean_files}
    cmd = [sys.executable, "-m", "pytest", *clean_files, "-q", "--no-header",
           "-p", "no:cacheprovider", *[str(x) for x in extra_args]]
    rules = load_rules(root_res)
    if rules.get("error"):
        return {"ok": False, "shard": params.get("shard_id"), "files": clean_files,
                "error": rules["error"], "duration_s": 0.0,
                "passed": 0, "failed": 0, "errors": 1, "skipped": 0, "failures": []}
    sb_conf = sandbox_config(rules)
    want_iso = params.get("sandbox")
    if want_iso is None:
        want_iso = bool(sb_conf.get("enabled", True))
    t0 = time.time()
    iso: Dict[str, Any] = no_isolation_info()
    try:
        if want_iso:
            # 每片一份沙箱：优先 bwrap namespace，不可用时按规则降级到 worktree/copy
            with Sandbox(root_res, name=f"shard-{params.get('shard_id') or 'x'}",
                         copy=str(sb_conf.get("copy") or "auto"),
                         env_extra=sb_conf.get("env"),
                         backend=str(sb_conf.get("backend") or "auto"),
                         allow_degraded=bool(sb_conf.get("allow_degraded", True)),
                         network=bool(sb_conf.get("network", False))) as box:
                iso = box.info()
                proc = box.run(cmd, timeout=timeout)
                iso = box.info()
        else:
            proc = subprocess.run(cmd, cwd=str(root_res), capture_output=True, text=True,
                                  timeout=timeout)
        out = (proc.stdout or "") + (proc.stderr or "")
        code = proc.returncode
    except SandboxError as exc:
        # 沙箱起不来就判失败，不允许退回原地执行——那等于静默失去隔离
        info = no_isolation_info()
        info.update({"backend": "failed", "fallback_reason": str(exc)})
        return {"ok": False, "shard": params.get("shard_id"), "files": clean_files,
                "error": f"sandbox_failed: {exc}", "sandbox": info,
                "duration_s": round(time.time() - t0, 2),
                "passed": 0, "failed": 0, "errors": 1, "skipped": 0, "failures": []}
    except subprocess.TimeoutExpired:
        return {"ok": False, "shard": params.get("shard_id"), "files": clean_files,
                "error": f"timeout {timeout:g}s", "duration_s": round(time.time() - t0, 2),
                "sandbox": iso,
                "passed": 0, "failed": 0, "errors": 1, "skipped": 0, "failures": []}
    except OSError as exc:
        return {"ok": False, "shard": params.get("shard_id"), "files": clean_files,
                "error": f"exec_failed: {exc}", "duration_s": round(time.time() - t0, 2),
                "sandbox": iso,
                "passed": 0, "failed": 0, "errors": 1, "skipped": 0, "failures": []}
    stats = _parse(out)
    # pytest 退出码 5 = 没收集到用例：记为成功但空结果，由 report 按阶段判 empty
    return {"ok": code in (0, 5), "shard": params.get("shard_id"), "files": clean_files,
            "no_tests": code == 5, "sandbox": iso,
            "code": code, "cmd": cmd, "tail": out[-3000:], **stats,
            "duration_s": round(stats["duration_s"] or (time.time() - t0), 2)}


def run_shards(params: Dict[str, Any], concurrency: int = DEFAULT_CONCURRENCY,
               ctx: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """按 plan 结果并发跑各片（线程池；每片本身是独立 pytest 子进程）。

    pool.map 保序，返回结果顺序与 plan 的 s1..sN 一致；concurrency<=1 时串行。
    """
    shards = params.get("shards") or []
    if not isinstance(shards, list) or not shards:
        return []
    repo_root = params.get("repo_root") or ""
    extra_args = params.get("extra_args") or []
    timeout_s = params.get("timeout_s") or 900
    jobs = [{
        "repo_root": repo_root,
        "files": (shard.get("files") or []) if isinstance(shard, dict) else [],
        "shard_id": shard.get("id") if isinstance(shard, dict) else None,
        "timeout_s": timeout_s,
        "extra_args": extra_args,
    } for shard in shards]
    try:
        workers = max(1, min(int(concurrency or DEFAULT_CONCURRENCY), len(jobs)))
    except (TypeError, ValueError):
        workers = min(DEFAULT_CONCURRENCY, len(jobs))
    if workers > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(lambda job: run_shard(job, ctx), jobs))
    return [run_shard(job, ctx) for job in jobs]


def _count_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _count_num(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _sandbox_report(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    boxes = [r.get("sandbox") for r in rows if isinstance(r.get("sandbox"), dict)]
    levels = sorted({str(b.get("isolation_level") or "unknown") for b in boxes})
    return {
        "levels": levels,
        "all_host_isolated": bool(boxes) and all(
            bool(b.get("host_isolated")) for b in boxes),
        "any_degraded": any(bool(b.get("degraded")) for b in boxes),
    }


def report(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
           ) -> Dict[str, Any]:
    """params：repo、shards（各片回执列表）、out_dir、title、stage、tests_found"""
    root = Path(params.get("repo_root") or params.get("repo") or "")
    rules = load_rules(root if root.is_dir() else None)
    if rules.get("error"):
        return {"ok": False, "action": "report", "error": rules["error"]}
    policy = resolve_stage(params.get("stage"), rules)
    if policy.get("unknown"):
        return {"ok": False, "action": "report", "error": f"unknown_stage:{policy['name']}"}

    raw_shards = params.get("shards")
    if raw_shards is None:
        raw_shards = []
    invalid_shards = 0
    if not isinstance(raw_shards, list):
        invalid_shards += 1
        raw_shards = []
    rows = []
    seen_shard_ids = set()
    dup_shards = 0
    for s in raw_shards:
        r = s.get("result") if isinstance(s, dict) and "result" in s else s
        if isinstance(r, dict) and isinstance(r.get("files"), list) and r.get("files"):
            sid = r.get("shard")
            if sid not in (None, ""):
                try:
                    duplicate = sid in seen_shard_ids
                except TypeError:
                    invalid_shards += 1
                    continue
                if duplicate:
                    dup_shards += 1
                    invalid_shards += 1
                    continue
                seen_shard_ids.add(sid)
            rows.append(r)
        else:
            invalid_shards += 1

    expected_raw = params.get("expected_shards")
    expected: Optional[int] = None
    if expected_raw not in (None, ""):
        if isinstance(expected_raw, bool):
            invalid_shards += 1
        else:
            try:
                expected = int(expected_raw)
                if expected < 0:
                    raise ValueError
            except (TypeError, ValueError):
                invalid_shards += 1
    missing_shards = max(0, expected - len(rows)) if expected is not None else 0
    if expected is not None and len(rows) > expected:
        invalid_shards += len(rows) - expected

    passed = sum(_count_int(r.get("passed")) for r in rows)
    failed = sum(_count_int(r.get("failed")) for r in rows)
    errors = sum(_count_int(r.get("errors")) for r in rows) + invalid_shards + missing_shards
    skipped = sum(_count_int(r.get("skipped")) for r in rows)
    duration = round(sum(_count_num(r.get("duration_s")) for r in rows), 2)
    failures = [f for r in rows for f in (r.get("failures") or []) if isinstance(f, dict)]

    all_rows_ok = bool(rows) and all(bool(r.get("ok")) for r in rows)
    no_verified_tests = failed == 0 and errors == 0 and passed == 0 and (
        not rows or all_rows_ok)
    if no_verified_tests and (not rows or expected in (None, len(rows))):
        ok = not policy.get("strict")
        verdict = "empty"
    else:
        ok = failed == 0 and errors == 0 and all_rows_ok
        verdict = "pass" if ok else "fail"
    # 三态证据裁决（口径引自 pstack 的 verify-this，cursor/plugins, MIT）：
    #   pass -> VERIFIED、fail -> NOT VERIFIED、empty/不完整 -> INCONCLUSIVE。
    # 退出码不变（0/1/2），只多一层“证据到不到底”的语义。
    evidence_state = ("VERIFIED" if verdict == "pass"
                      else "NOT VERIFIED" if verdict == "fail" else "INCONCLUSIVE")
    sandbox_summary = _sandbox_report(rows)
    sandbox_levels = ", ".join(sandbox_summary["levels"]) or "unknown"
    sandbox_host = "全部" if sandbox_summary["all_host_isolated"] else "未全覆盖"
    sandbox_degraded = "是" if sandbox_summary["any_degraded"] else "否"

    out_dir = Path(params.get("out_dir") or ".")
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = params.get("repo") or params.get("repo_root") or ""
    title = params.get("title") or "发布前测试报告"

    md = [f"# {title}", "",
          f"- 仓库：`{repo}`",
          f"- 触发阶段：`{policy['name']}`（{policy.get('note', '')}）",
          f"- 结论：**{'通过' if ok else ('未找到测试' if verdict == 'empty' else '未通过')}**",
          f"- 证据结论：**{evidence_state}**（{verdict}）",
          f"- 隔离：{sandbox_levels}；宿主隔离={sandbox_host}；降级={sandbox_degraded}",
          f"- 用例：{passed} passed / {failed} failed / {errors} errors / {skipped} skipped",
          f"- 分片：{len(rows)} 片，耗时合计 {duration}s", "",
          "## 分片明细", "", "| 分片 | 文件 | passed | failed | errors | 耗时 | 结论 |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        shard = str(r.get('shard') or '').replace('|', '\\|')
        md.append(f"| {shard} | "
                  f"{len(r.get('files') or [])} | {_count_int(r.get('passed'))} | "
                  f"{_count_int(r.get('failed'))} | {_count_int(r.get('errors'))} | "
                  f"{_count_num(r.get('duration_s'))}s | "
                  f"{'ok' if r.get('ok') else 'fail'} |")
    if invalid_shards or missing_shards:
        md += ["", f"> 分片不完整：异常 {invalid_shards} 个，缺失 {missing_shards} 个。"]
    if failures:
        md += ["", "## 失败用例", ""]
        for f in failures[:50]:
            test = str(f.get("test") or "").replace("|", "\\|")
            reason = str(f.get("reason") or "").replace("|", "\\|").replace("\n", " ")
            md.append(f"- `{test}`（{f.get('kind')}）{reason}")
    md_text = "\n".join(md) + "\n"

    def esc(value: Any) -> str:
        return _html.escape(str(value if value is not None else ""), quote=True)

    html_rows = "".join(
        f"<tr><td>{esc(r.get('shard'))}</td><td>{len(r.get('files') or [])}</td>"
        f"<td>{_count_int(r.get('passed'))}</td><td>{_count_int(r.get('failed'))}</td>"
        f"<td>{_count_int(r.get('errors'))}</td>"
        f"<td>{_count_num(r.get('duration_s'))}s</td>"
        f"<td class=\"{'ok' if r.get('ok') else 'bad'}\">"
        f"{'ok' if r.get('ok') else 'fail'}</td></tr>"
        for r in rows)
    fail_html = ""
    if failures:
        fail_html = ("<h2>失败用例</h2><ul>" + "".join(
            f"<li><code>{esc(f.get('test'))}</code>（{esc(f.get('kind'))}）"
            f"{esc(f.get('reason'))}</li>" for f in failures[:50]) + "</ul>")
    html = f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<title>{esc(title)}</title>
<style>body{{font:14px/1.6 -apple-system,Segoe UI,sans-serif;margin:32px;color:#222}}
h1{{font-size:20px}} table{{border-collapse:collapse;margin-top:12px}}
td,th{{border:1px solid #ddd;padding:6px 10px}} .ok{{color:#0a7}} .bad{{color:#c00;font-weight:600}}
.summary{{margin:8px 0 16px}} code{{background:#f4f4f4;padding:1px 4px;border-radius:3px}}</style>
<h1>{esc(title)}</h1>
<div class="summary">结论：<b class="{'ok' if ok else 'bad'}">{'通过' if ok else '未通过'}</b>　
用例 {passed} passed / {failed} failed / {errors} errors / {skipped} skipped　
分片 {len(rows)}，耗时合计 {duration}s　
证据结论：<b>{evidence_state}</b>（{verdict}）</div>
<div>隔离：{esc(sandbox_levels)}；宿主隔离={esc(sandbox_host)}；降级={esc(sandbox_degraded)}</div>
<div>仓库：<code>{esc(repo)}</code></div>
<table><thead><tr><th>分片</th><th>文件</th><th>passed</th><th>failed</th><th>errors</th>
<th>耗时</th><th>结论</th></tr></thead><tbody>{html_rows}</tbody></table>
{fail_html}
</html>"""

    md_path = out_dir / "release_test_report.md"
    html_path = out_dir / "release_test_report.html"
    summary_path = out_dir / "release_test_summary.json"
    md_path.write_text(md_text, encoding="utf-8")
    html_path.write_text(html, encoding="utf-8")
    summary = {"ok": ok, "verdict": verdict, "evidence_state": evidence_state,
               "stage": policy["name"], "sandbox": sandbox_summary,
               "passed": passed, "failed": failed,
               "errors": errors, "skipped": skipped, "duration_s": duration,
               "shards": len(rows), "expected_shards": expected,
               "invalid_shards": invalid_shards, "missing_shards": missing_shards,
               "failures": failures,
               "report_md": str(md_path), "report_html": str(html_path)}
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"action": "report", **summary, "summary_json": str(summary_path),
            "markdown": md_text[:1500]}


def policy(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """params：stage（可选）→ 返回触发阶段表与当前阶段的预算/判定口径。"""
    root = Path(params.get("repo_root") or "")
    rules = load_rules(root if root.is_dir() else None)
    if rules.get("error"):
        return {"ok": False, "action": "policy", "error": rules["error"]}
    merged = {name: resolve_stage(name, rules) for name in
              set(STAGES) | set(rules.get("stages") or {})}
    cur = resolve_stage(params.get("stage"), rules)
    return {"ok": True, "action": "policy", "stage": cur.get("name"),
            "current": cur, "stages": merged, "default": DEFAULT_STAGE,
            "rules_source": rules.get("source"),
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


def _main(argv: Optional[Sequence[str]] = None) -> int:
    """CI/命令行入口：退出码 0 通过，1 未通过，2 参数/规则/依赖错误。"""
    import argparse

    ap = argparse.ArgumentParser(
        prog="python -m multi_agent.integrations.release_test",
        description="发布前测试闸门：plan -> run_shard -> report")
    ap.add_argument("--repo", default=".", help="待测仓库根目录")
    ap.add_argument("--stage", default=DEFAULT_STAGE,
                    help="触发阶段：pre_push / release / nightly（或项目自定义阶段）")
    ap.add_argument("--shards", type=int, default=None, help="覆盖阶段默认分片数")
    ap.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                    help=f"并行跑片线程数（默认 {DEFAULT_CONCURRENCY}，1=串行）")
    ap.add_argument("--out", default=".", help="报告输出目录")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON 汇总")
    args = ap.parse_args(list(argv) if argv is not None else None)

    plan_out = plan({"repo_root": args.repo, "stage": args.stage, "shards": args.shards})
    if not plan_out.get("ok"):
        err = {"ok": False, "error": plan_out.get("error") or "plan_failed"}
        if args.json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            print(f"release_test: {err['error']}", file=sys.stderr)
        return 2

    extra_args = ((plan_out.get("rules") or {}).get("extra_args") or [])
    timeout_s = ((plan_out.get("policy") or {}).get("timeout_s") or 900)
    shard_results = run_shards({
        "repo_root": args.repo,
        "shards": plan_out.get("shards") or [],
        "timeout_s": timeout_s,
        "extra_args": extra_args,
    }, concurrency=args.concurrency)

    expected = (plan_out.get("topology") or {}).get("shards", len(plan_out.get("shards") or []))
    out = report({
        "repo": args.repo,
        "repo_root": args.repo,
        "shards": shard_results,
        "tests_found": plan_out.get("tests", 0),
        "expected_shards": expected,
        "stage": args.stage,
        "out_dir": args.out,
        "title": "发布前测试报告",
    })
    if out.get("error"):
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"release_test: {out['error']}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"release_test: {out.get('verdict')} ({out.get('passed', 0)} passed / "
              f"{out.get('failed', 0)} failed / {out.get('errors', 0)} errors)")
        print(f"md:   {out.get('report_md')}")
        print(f"html: {out.get('report_html')}")
        print(f"json: {out.get('summary_json')}")
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
