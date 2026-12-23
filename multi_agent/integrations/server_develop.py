"""Server Develop：输入需求 → DSH 开发经理（Supervisor）拆给多个原生子 Agent 开发
→ 汇总 → 代码评审 + 发布前测试 → 有问题打回同一个 Supervisor 会话继续修 →
通过后生成带 DAG 调用图的发布包。

和 game_server 发布链的分工
--------------------------
``game_server_release`` 是工单驱动的固定 DAG（开发报告 → 拆包 → 开发 → 审计 →
风控 → 报告）；这里是一条**按轮次循环**的开发流程：

    需求 ──▶ Supervisor（DSH 会话）──▶ subagent × 1..10（复杂度决定）──▶ 汇总
                  │
                  └──────────────▶ reviewer/review ──▶ tester/plan|run|report
                  ▲                                      │
                  └────── review/test 有问题再打回 ───────┘
                                                         │ 全部通过
                                                         ▼
                                                    发布包（patch + 报告 + manifest）

两条边界
--------
1. **改的是隔离副本**：``source_repo`` 先复制到 ``out_dir/repo`` 并初始化 git
   基线，开发/评审/测试都在副本上跑，不动原始仓库；
2. **评审与测试是确定性能力**：直接复用 ``code_review.review`` 与
   ``release_test.plan/run_shards/report``，失败/未定位/缺分片不会被当作通过；
   只有 review verdict=pass 且 release 阶段 test verdict=pass 才发布。

DSH 开发会话默认走 ``DSHChatSession``（同一个 sessionId 跨轮续聊）；示例/测试可
注入 ``TicketDeveloper`` 或自定义 developer，不依赖外部模型。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from . import code_review as REVIEW
from . import game_server_dev as DEV
from . import release_test as TEST
from . import server_develop_graph as GRAPH

#: 迭代轮次上限的硬边界（页面/接口也按这个范围校验）
MIN_ROUNDS = 1
MAX_ROUNDS = 8

#: 复制仓库时跳过的目录/文件；`.env` 等敏感文件不进入工作副本
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "out",
             ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build",
             ".secrets"}
# 前缀匹配（`.env`、`.env.local`、`id_rsa`）与后缀匹配（`server.key`、`cert.pem`）
# 必须分开，否则 `startswith(".key")` 匹配不到 `server.key`。
SKIP_FILE_PREFIXES = (".env", "id_rsa", "id_ed25519")
SKIP_FILE_SUFFIXES = (".pem", ".key")
SKIP_FILE_NAMES = {"llm.local.json"}
# 兼容旧引用：保留合并后的模式元组（按前缀语义），新代码用上下面的显式判断。
SKIP_FILE_PATTERNS = SKIP_FILE_PREFIXES + SKIP_FILE_SUFFIXES

SUPERVISOR_SYSTEM = """# Server Develop · 开发经理（Supervisor）

你是开发经理（Supervisor）。当前工作目录是仓库根，仓库已经复制到隔离副本。
你的职责不是自己一个人把全部代码写完，而是拆单、并行派给开发子 Agent，最后汇总：

1. 先读需求和仓库，评估复杂度，再决定开发子 Agent 的数量：
   - 单文件 / 小改动：1 个；
   - 2–3 个模块：2–3 个；
   - 多模块 / 多文件且可并行：4–6 个；
   - 跨子系统 / 非常复杂：7–10 个（最多 10 个）。
   数量按复杂度决定，不要为了凑数硬拆；但涉及多个模块/文件时不能只由你一个人写。
2. 使用 DSH 原生 `subagent` 工具（不是 `subagent_fork`，除非确实要继承上下文）
   并行创建这些开发子 Agent。每个子 Agent 的提示词必须写清：
   - 负责的文件/模块范围；
   - 要实现或修复的内容、验收点；
   - 禁止修改的范围。
   不同子 Agent 的文件范围必须互不重叠。
3. 子 Agent 只改各自范围，不要 git commit / tag / push。你负责拆单、检查结果、
   处理冲突和遗漏，必要时补充派活或重试。
4. 等所有子 Agent 完成后，你必须汇总：
   - 复杂度判断；
   - 实际开了几个子 Agent；每个负责什么、改了什么；
   - 是否全部完成、哪些失败或未覆盖；
   - 合并后的剩余风险。
5. 最终代码评审和发布前测试由系统统一执行；你不需要自己运行 pytest，
   但可以读文件、检查代码。
6. 不要只输出计划：现在直接调用 `subagent` 工具并等待结果，最后给汇总。

约束：

- 只修改当前工作目录内的文件，不要改仓库外路径；
- 不要 git commit / git tag / git push；
- 保留已有测试，不要为了通过而删除、跳过或弱化测试；
- 不要伪造子 Agent 的完成结果；失败/未完成的要如实说明；
- 需求没有要求时不要引入新依赖、不要打印密钥或令牌。
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _short(value: Any, limit: int = 4000) -> str:
    text = value if isinstance(value, str) else str(value or "")
    return text if len(text) <= limit else text[:limit] + f"\n…（截断，共 {len(text)} 字符）"


def _first_summary_line(value: Any, limit: int = 80) -> str:
    for line in str(value or "").splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            return text[:limit]
    return "-"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_sensitive_name(name: str) -> bool:
    """敏感文件/目录判断：前缀、后缀与精确文件名分开匹配。"""
    if name in SKIP_DIRS or name in SKIP_FILE_NAMES:
        return True
    if any(name == p or name.startswith(p) for p in SKIP_FILE_PREFIXES):
        return True
    return any(name.endswith(p) for p in SKIP_FILE_SUFFIXES)


def _is_sensitive_rel(rel: Path) -> bool:
    return any(_is_sensitive_name(part) for part in rel.parts)


def _ignore_for_copy(directory: str, names: Sequence[str]) -> set:
    ignored = set()
    for name in names:
        path = os.path.join(directory, name)
        # 符号链接可能指向仓库外的敏感文件，不跟随复制
        if _is_sensitive_name(name) or os.path.islink(path):
            ignored.add(name)
    return ignored


def _source_files_for_copy(src: Path) -> Optional[List[Path]]:
    """取源仓库应复制的文件（已跟踪 + 未忽略的未跟踪文件，遵循 .gitignore）。

    非 git 仓库或命令失败时返回 None，由调用方回退到目录遍历。
    """
    probe = _git(src, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or (probe.stdout or "").strip() != "true":
        return None
    proc = _git(src, "ls-files", "-z", "-c", "-o", "--exclude-standard")
    if proc.returncode != 0:
        return None
    files: List[Path] = []
    for raw in (proc.stdout or "").split("\0"):
        if not raw:
            continue
        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts:
            continue
        if _is_sensitive_rel(rel):
            continue
        p = src / rel
        if p.is_file() and not p.is_symlink():
            files.append(rel)
    return files


def _git(repo: Path, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, timeout=timeout)


def prepare_repo(source_repo: str, work_repo: str) -> Dict[str, Any]:
    """把源仓库复制到隔离工作副本，并建一个基线 commit 供 workspace 评审。"""
    src = Path(source_repo).expanduser()
    if not src.is_dir():
        return {"ok": False, "error": f"源仓库不存在：{source_repo}"}
    if src.resolve() == Path(work_repo).resolve():
        return {"ok": False, "error": "源仓库与工作副本不能是同一目录"}
    dst = Path(work_repo)
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        allowed = _source_files_for_copy(src)
        if allowed is None:
            shutil.copytree(src, dst, ignore=_ignore_for_copy)
        else:
            dst.mkdir(parents=True, exist_ok=True)
            for rel in allowed:
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src / rel, target)
    except (OSError, shutil.Error) as exc:
        return {"ok": False, "error": f"复制仓库失败：{type(exc).__name__}: {exc}"}
    # 评审的 workspace 模式要求仓库是 git 仓库；给副本建一个基线 commit。
    for args in (("init", "-q"), ("config", "user.email", "server-develop@local"),
                 ("config", "user.name", "Server Develop"),
                 ("add", "-A"), ("commit", "-q", "-m", "server-develop: baseline")):
        proc = _git(dst, *args)
        if proc.returncode != 0:
            return {"ok": False, "error": "准备 git 基线失败：" +
                    _short(proc.stderr or proc.stdout, 1000)}
    rev = _git(dst, "rev-parse", "HEAD")
    baseline_sha = (rev.stdout or "").strip() if rev.returncode == 0 else ""
    return {"ok": True, "source_repo": str(src.resolve()),
            "work_repo": str(dst.resolve()), "baseline_sha": baseline_sha}


def changed_files(repo: Path) -> List[Dict[str, str]]:
    """工作区里相对基线改动的文件（含未跟踪文件）。"""
    proc = _git(repo, "status", "--porcelain=v1", "--untracked-files=all")
    rows: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            continue
        # porcelain v1：两位状态 + 空格 + 路径（前导空格不能丢）
        status = line[:2].strip()
        path = line[3:].strip()
        if " -> " in path:  # rename
            path = path.split(" -> ", 1)[1].strip()
        rows.append({"status": status, "path": path})
    return rows


def _review(repo: Path, round_dir: Path,
            baseline_sha: str = "") -> Dict[str, Any]:
    """调用 code-review 技能对应的确定性实现（审相对初始基线的累计改动）。"""
    params: Dict[str, Any] = {
        "repo_root": str(repo),
        "mode": "workspace",
        # 在面板的后台线程里跑；显式 thread 避免线程里再起 spawn 进程池。
        "executor": "thread",
        "concurrency": 2,
    }
    if baseline_sha:
        params["base"] = baseline_sha
    res = REVIEW.review(params)
    round_dir.mkdir(parents=True, exist_ok=True)
    path = round_dir / "code_review.json"
    path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    findings = res.get("findings") or []
    return {
        "ok": bool(res.get("ok")) and str(res.get("verdict") or "") == "pass",
        "verdict": str(res.get("verdict") or "suspect"),
        "decision": str(res.get("decision") or res.get("verdict") or "suspect"),
        "error": str(res.get("error") or ""),
        "counts": res.get("counts") or {},
        "stats": res.get("stats") or {},
        "notes": res.get("notes") or [],
        "findings": findings[:100],
        "total_findings": len(findings),
        "artifact": str(path),
    }


def _test(repo: Path, round_dir: Path, stage: str = "release") -> Dict[str, Any]:
    """调用 test-gate 技能对应的确定性实现：plan → 并行跑片 → report。"""
    plan = TEST.plan({"repo_root": str(repo), "stage": stage})
    if not plan.get("ok"):
        return {"ok": False, "verdict": "fail", "error": str(plan.get("error") or "plan failed"),
                "stage": stage, "passed": 0, "failed": 0, "errors": 1, "skipped": 0,
                "failures": [], "shards": 0, "markdown": "", "artifact": ""}
    out_dir = round_dir / "test"
    shards = TEST.run_shards({
        "repo_root": str(repo),
        "shards": plan.get("shards") or [],
        "extra_args": (plan.get("rules") or {}).get("extra_args") or [],
        "timeout_s": (plan.get("policy") or {}).get("timeout_s") or 600,
    }, concurrency=2)
    rep = TEST.report({
        "repo_root": str(repo),
        "repo": str(repo),
        "shards": shards,
        "tests_found": plan.get("tests"),
        "expected_shards": (plan.get("topology") or {}).get("shards"),
        "stage": stage,
        "out_dir": str(out_dir),
        "title": "Server Develop 发布前测试报告",
    })
    md_path = Path(str(rep.get("report_md") or ""))
    md_text = ""
    if md_path.is_file():
        try:
            md_text = md_path.read_text(encoding="utf-8")
        except OSError:
            md_text = ""
    verdict = str(rep.get("verdict") or ("pass" if rep.get("ok") else "fail"))
    return {
        "ok": bool(rep.get("ok")) and verdict == "pass",
        "verdict": verdict,
        "error": str(rep.get("error") or ""),
        "stage": str(rep.get("stage") or stage),
        "passed": int(rep.get("passed") or 0),
        "failed": int(rep.get("failed") or 0),
        "errors": int(rep.get("errors") or 0),
        "skipped": int(rep.get("skipped") or 0),
        "shards": int(rep.get("shards") or 0),
        "duration_s": float(rep.get("duration_s") or 0),
        "tests_found": int(plan.get("tests") or 0),
        "failures": (rep.get("failures") or [])[:50],
        "tests_plan": {"tests": plan.get("tests"), "shards": plan.get("shards"),
                       "policy": plan.get("policy")},
        "markdown": _short(md_text or rep.get("markdown") or "", 8000),
        "artifact": str(rep.get("report_md") or md_path),
        "summary_json": str(rep.get("summary_json") or ""),
    }


def _feedback(round_no: int, review: Dict[str, Any], test: Dict[str, Any]) -> str:
    lines = [f"第 {round_no} 轮检查未通过，请在同一个仓库继续修："]
    if not review.get("ok"):
        lines.append(f"\n代码评审 verdict={review.get('verdict')}：")
        for f in (review.get("findings") or [])[:20]:
            lines.append(f"- [{f.get('severity')}] {f.get('code') or f.get('rule')}: "
                         f"{f.get('path')}:{f.get('start_line') or f.get('line') or ''} "
                         f"{f.get('message') or ''}")
        if not review.get("findings"):
            lines.append(f"- 评审失败：{review.get('error') or '没有可用发现'}")
    if not test.get("ok"):
        lines.append(f"\n测试 verdict={test.get('verdict')} "
                     f"(passed={test.get('passed')} failed={test.get('failed')} "
                     f"errors={test.get('errors')})：")
        for f in (test.get("failures") or [])[:20]:
            lines.append(f"- {f.get('test') or f.get('name')}: "
                         f"{_short(f.get('reason') or '', 300)}")
        if not test.get("failures") and test.get("error"):
            lines.append(f"- 测试失败：{test.get('error')}")
        elif test.get("verdict") == "empty":
            lines.append("- 没有找到可运行测试；请补充测试或确认 release 阶段规则。")
    lines.append("\n只修本轮问题，不要 git commit，完成后简要说明改动。")
    return "\n".join(lines)


class DSHDeveloper:
    """用同一个 DSH Supervisor 会话多轮派工/开发的默认实现。"""

    kind = "dsh"

    def __init__(self, repo_root: str, *, provider: str = "deepseek-official",
                 model: str = "deepseek-flash", permission_mode: str = "workspace-write",
                 timeout_s: float = 900.0, dsh_home: Any = None,
                 command: Any = "dsh", profile: str = "sdk"):
        from .dsh_subagents import DSHChatSession

        self.repo_root = str(repo_root)
        self.session = DSHChatSession(
            command=command, profile=profile, cwd=self.repo_root,
            provider=provider, model=model, permission_mode=permission_mode,
            timeout_s=float(timeout_s), dsh_home=dsh_home)
        self.timeout_s = float(timeout_s)

    def start(self) -> Dict[str, Any]:
        try:
            self.session.start()
        except Exception as exc:  # noqa: BLE001 - 启动失败要显示，不让后台线程挂掉
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "session_id": self.session.session_id}

    def fix(self, *, requirement: str, feedback: str, round_no: int,
            max_rounds: int) -> Dict[str, Any]:
        del max_rounds
        if round_no == 1:
            prompt = (f"{SUPERVISOR_SYSTEM}\n\n## 用户需求\n{requirement}\n\n"
                      "当前是第 1 轮开发。请先评估复杂度，决定子 Agent 数量，"
                      "调用 `subagent` 工具并行开发，最后汇总。")
        else:
            prompt = (f"{SUPERVISOR_SYSTEM}\n\n"
                      f"## 用户需求（保持不变）\n{requirement}\n\n"
                      f"## 系统回传的评审/测试结果\n{feedback}\n\n"
                      "请继续作为同一个开发经理：重新判断需要补充/调整的子 Agent，"
                      "调用 `subagent` 工具修复问题，并汇总。")
        out = self.session.prompt(prompt, timeout_s=self.timeout_s)
        subagents = out.get("subagents") if isinstance(out.get("subagents"), dict) else {
            "started": [], "finished": []}
        if not out.get("ok"):
            return {"ok": False, "error": str(out.get("error") or "dsh_failed"),
                    "detail": out.get("detail"),
                    "session_id": out.get("session_id") or self.session.session_id,
                    "root_session_id": self.session.session_id,
                    "summary": _short(out.get("text") or "", 1000),
                    "subagents": subagents}

        def direct_started(events: Dict[str, Any]) -> List[Dict[str, Any]]:
            return [item for item in (events.get("started") or [])
                    if isinstance(item, dict)
                    and item.get("parentSessionId") == self.session.session_id]

        direct = direct_started(subagents)
        if not direct:
            # 模型有时会自己直接写完。这里必须纠正一次：开发经理要调用 DSH 原生
            # subagent 工具把工作拆给子 Agent，而不是退化成单机开发。
            correction = (
                "【开发经理流程检查】你刚才没有调用 `subagent` 工具。"
                "这不符合流程：必须把开发任务分给至少 1 个开发子 Agent"
                "（复杂任务按复杂度决定 1–10 个），再自己检查和汇总。"
                "请现在继续操作同一个仓库：先评估，调用 `subagent` 工具并行开发，"
                "等待子 Agent 完成后汇总；不要自己一个人直接把全部代码写完。"
            )
            out2 = self.session.prompt(correction, timeout_s=self.timeout_s)
            sub2 = out2.get("subagents") if isinstance(out2.get("subagents"), dict) else {
                "started": [], "finished": []}
            subagents = {
                "started": list(subagents.get("started") or []) + list(sub2.get("started") or []),
                "finished": list(subagents.get("finished") or []) + list(sub2.get("finished") or []),
            }
            if not out2.get("ok"):
                return {"ok": False, "error": str(out2.get("error") or "dsh_failed"),
                        "detail": out2.get("detail"),
                        "session_id": out2.get("session_id") or self.session.session_id,
                        "root_session_id": self.session.session_id,
                        "summary": _short(out2.get("text") or out.get("text") or "", 1000),
                        "subagents": subagents, "correction_failed": True}
            out = out2
            direct = direct_started(subagents)
        if not direct:
            return {"ok": False, "error": "supervisor_no_subagents",
                    "detail": "开发经理没有调用 subagent 工具，未形成多 Agent 开发",
                    "session_id": out.get("session_id") or self.session.session_id,
                    "root_session_id": self.session.session_id,
                    "summary": _short(out.get("text") or "", 4000),
                    "subagents": subagents}
        return {"ok": True, "summary": _short(out.get("text") or "", 4000),
                "session_id": out.get("session_id") or self.session.session_id,
                "root_session_id": self.session.session_id,
                "duration_ms": out.get("duration_ms"),
                "subagents": subagents,
                "direct_developer_agents": len(direct)}

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            pass


class TicketDeveloper:
    """离线示例/测试用：把预置 edits 应用到工作副本（零 token）。"""

    kind = "demo"

    def __init__(self, edits: Iterable[Dict[str, Any]], *, repo_root: str,
                 out_dir: str, ticket_id: str = "demo"):
        self.edits = [e for e in edits if isinstance(e, dict)]
        self.repo_root = repo_root
        self.out_dir = out_dir
        self.ticket_id = ticket_id
        self._applied = False

    def start(self) -> Dict[str, Any]:
        return {"ok": True}

    def fix(self, *, requirement: str, feedback: str, round_no: int,
            max_rounds: int) -> Dict[str, Any]:
        del requirement, feedback, max_rounds
        if self._applied or round_no > 1:
            return {"ok": True, "summary": "预设补丁已应用，没有更多改动。",
                    "session_id": "demo"}
        files = sorted({str(e.get("file")) for e in self.edits if e.get("file")})
        if not files:
            return {"ok": True, "summary": "示例没有需要应用的补丁。", "session_id": "demo"}
        res = DEV.implement({
            "workstream": {"id": "demo", "ticket_id": self.ticket_id,
                           "files": files, "edits": self.edits},
            "repo_root": self.repo_root,
            "out_dir": self.out_dir,
            "ticket_id": self.ticket_id,
        })
        self._applied = True
        applied_any = int(res.get("chars") or 0) > 0 and any(
            f.get("status") == "modified" for f in (res.get("files") or []))
        if not res.get("ok"):
            return {"ok": False, "error": "预设补丁语法检查失败",
                    "detail": res.get("tests"), "summary": res.get("summary") or ""}
        if not applied_any:
            return {"ok": False, "error": "预设补丁没有命中任何文件",
                    "detail": res.get("notes"), "summary": res.get("summary") or ""}
        return {"ok": True, "summary": _short(res.get("summary") or "", 2000),
                "session_id": "demo", "patch": res.get("patch"),
                "applied": applied_any}

    def close(self) -> None:
        return None


def _publish(repo: Path, out_dir: Path, run: Dict[str, Any]) -> Dict[str, Any]:
    """评审+测试通过后出发布包：最终补丁、报告、manifest、证据文件。"""
    _git(repo, "add", "-A")
    # 打包前先扫密钥：命中即拒绝，不能先写补丁/报告/证据到 release 目录。
    baseline = str(run.get("baseline_sha") or "") or "HEAD"
    sensitive = _staged_sensitive_paths(repo, baseline)
    if sensitive:
        raise RuntimeError("暂存区包含敏感路径，拒绝打包：" +
                           ", ".join(sensitive[:20]))
    scan = _scan_release_secrets(repo)
    if not scan.get("ok"):
        raise RuntimeError("密钥扫描未通过，拒绝打包：" +
                           _short(scan.get("output") or "", 2000))
    release = out_dir / "release"
    release.mkdir(parents=True, exist_ok=True)
    patch_proc = _git(repo, "diff", "--cached", baseline, "--binary")
    patch = patch_proc.stdout or ""
    patch_path = release / "patch.diff"
    patch_path.write_text(patch, encoding="utf-8")
    # 复制最后一轮评审/测试证据
    last_round = run["rounds"][-1] if run.get("rounds") else {}
    copied: List[str] = []
    for key in ("review", "test"):
        src = str((last_round.get(key) or {}).get("artifact") or "")
        if key == "test":
            if not src:
                continue
            for p in (Path(src), Path(src).with_suffix(".html"),
                      Path(src).with_name("release_test_summary.json")):
                if p.is_file():
                    dst = release / p.name
                    shutil.copy2(p, dst)
                    copied.append(str(dst))
        elif src and Path(src).is_file():
            dst = release / Path(src).name
            shutil.copy2(src, dst)
            copied.append(str(dst))
    review = last_round.get("review") or {}
    test = last_round.get("test") or {}
    graph = run.get("call_graph") or {}
    lines = [
        "# Server Develop 发布报告", "",
        f"- 需求：{run.get('requirement')}",
        f"- 结论：**已通过评审与测试，生成发布包**",
        f"- 开发方式：`{run.get('developer_kind')}`"
        + (f"（session `{run.get('session_id')}`）" if run.get("session_id") else ""),
        f"- 轮次：{len(run.get('rounds') or [])} / {run.get('max_rounds')}",
        f"- 开发子 Agent：{graph.get('developer_agents', 0)} 个"
        f"（每轮：{json.dumps(graph.get('agents_by_round') or {}, ensure_ascii=False)}）",
        "- DAG 调用图：`call_graph.json` / `call_graph.md` / `pipeline_map.png`",
        f"- 代码评审：`{review.get('verdict')}`，发现 "
        f"{review.get('total_findings', len(review.get('findings') or []))} 条",
        f"- 发布前测试：`{test.get('verdict')}`，"
        f"{test.get('passed', 0)} passed / {test.get('failed', 0)} failed / "
        f"{test.get('errors', 0)} errors",
        f"- 补丁：`patch.diff`（{len(patch)} 字节）", "",
        "## 各轮结果", "",
        "| 轮次 | 开发 | 评审 | 测试 | 结论 |",
        "|---|---|---|---|---|",
    ]
    for r in run.get("rounds") or []:
        rv = r.get("review") or {}
        ts = r.get("test") or {}
        lines.append(f"| {r.get('round')} | "
                     f"{_first_summary_line((r.get('dev') or {}).get('summary'))} "
                     f"| {rv.get('verdict', '-')} | {ts.get('verdict', '-')} "
                     f"| {'通过' if r.get('passed') else '打回'} |")
    final_dev = (run.get("rounds") or [{}])[-1].get("dev") or {}
    lines += ["", "## Supervisor 汇总", "",
              str(final_dev.get("summary") or final_dev.get("error") or "-")]
    findings = review.get("findings") or []
    if findings:
        lines += ["", "## 最后一轮评审发现", ""]
        for f in findings[:30]:
            lines.append(f"- `{f.get('severity')}` {f.get('code')}: "
                         f"{f.get('path')}:{f.get('start_line') or ''} "
                         f"{f.get('message') or ''}")
    failures = test.get("failures") or []
    if failures:
        lines += ["", "## 最后一轮测试失败", ""]
        for f in failures[:30]:
            lines.append(f"- `{f.get('test')}`：{_short(f.get('reason') or '', 200)}")
    report_path = release / "release_report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    graph_copied: List[str] = []
    for name in ("call_graph.json", "call_graph.md",
                 "pipeline_map.png", "pipeline_map.json"):
        src = out_dir / name
        if src.is_file():
            dst = release / name
            shutil.copy2(src, dst)
            graph_copied.append(str(dst))
    files = [patch_path, report_path] + [Path(p) for p in copied] + [
        Path(p) for p in graph_copied]
    manifest = {
        "kind": "server-develop-release",
        "created_at": _now_iso(),
        "requirement": run.get("requirement"),
        "source_repo": run.get("source_repo"),
        "rounds": len(run.get("rounds") or []),
        "review_verdict": review.get("verdict"),
        "test_verdict": test.get("verdict"),
        "developer_kind": run.get("developer_kind"),
        "session_id": run.get("session_id"),
        "developer_agents": graph.get("developer_agents", 0),
        "agents_by_round": graph.get("agents_by_round") or {},
        "files": [{"path": p.name, "bytes": p.stat().st_size,
                   "sha256": _sha256_file(p)} for p in files if p.is_file()],
    }
    manifest_path = release / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    # 生成可直接下载/解压使用的压缩包：app/ 是开发后的完整仓库（不含 .git），
    # 根目录放补丁、报告、测试证据与使用说明。没有 exe/APK 构建工具时它是最小
    # 可用交付物；有项目自己的构建产物时也可以一起打进这个包。
    archive_name = f"server-develop-{out_dir.name}.zip"
    archive_path = release / archive_name
    usage = _bundle_usage(run, review, test)
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in _packaged_files(repo):
                path = repo / rel
                if path.is_file():
                    zf.write(path, "app/" + rel.as_posix())
            for path in files:
                if path.is_file():
                    zf.write(path, path.name)
            zf.write(manifest_path, manifest_path.name)
            zf.writestr("SERVER_DEVELOP_USAGE.md", usage)
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"生成压缩包失败：{type(exc).__name__}: {exc}") from exc
    return {
        "ok": True, "path": str(release), "patch": str(patch_path),
        "report": str(report_path), "manifest": str(manifest_path),
        "archive": str(archive_path), "archive_name": archive_name,
        "archive_bytes": archive_path.stat().st_size,
        "archive_sha256": _sha256_file(archive_path),
        "call_graph": str(release / "call_graph.json")
        if (release / "call_graph.json").is_file() else "",
        "call_graph_md": str(release / "call_graph.md")
        if (release / "call_graph.md").is_file() else "",
        "pipeline_map": str(release / "pipeline_map.png")
        if (release / "pipeline_map.png").is_file() else "",
        "report_markdown": _short("\n".join(lines), 12000),
        "files": [str(p) for p in files],
    }


def _staged_sensitive_paths(repo: Path, baseline: str) -> List[str]:
    """暂存区相对基线的敏感路径（patch.diff 会带出整份内容，必须拒绝）。"""
    proc = _git(repo, "diff", "--cached", "--name-only", "-z",
                "--diff-filter=ACMR", baseline)
    if proc.returncode != 0:
        return []
    out: List[str] = []
    for raw in (proc.stdout or "").split("\0"):
        if not raw:
            continue
        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts or _is_sensitive_rel(rel):
            out.append(raw)
    return sorted(out)


def _scan_release_secrets(repo: Path) -> Dict[str, Any]:
    """在最终暂存文件上运行包内密钥扫描器（失败即拒绝打包）。"""
    from ..secret_scan import scan_repo
    try:
        hits = scan_repo(repo, "tracked")
    except Exception as exc:
        return {"ok": False, "output": f"密钥扫描失败：{type(exc).__name__}: {exc}"}
    return {"ok": not hits, "output": "\n".join(hits)}


def _packaged_files(repo: Path) -> List[Path]:
    """发布包 app/ 的文件集合：git 已跟踪/未忽略文件，过滤敏感路径。"""
    proc = _git(repo, "ls-files", "-z")
    if proc.returncode == 0 and (proc.stdout or "").strip():
        out: List[Path] = []
        for raw in proc.stdout.split("\0"):
            if not raw:
                continue
            rel = Path(raw)
            if rel.is_absolute() or ".." in rel.parts:
                continue
            if _is_sensitive_rel(rel):
                continue
            p = repo / rel
            if p.is_file() and not p.is_symlink():
                out.append(rel)
        return sorted(out)
    root = repo.resolve()
    out = []
    for p in repo.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            p.resolve().relative_to(root)
        except ValueError:
            continue
        rel = p.relative_to(repo)
        if not _is_sensitive_rel(rel):
            out.append(rel)
    return sorted(out)


def _bundle_usage(run: Dict[str, Any], review: Dict[str, Any],
                  test: Dict[str, Any]) -> str:
    """交付包顶层使用说明：解压后从哪里开始、跑了什么检查。"""
    lines = [
        "# Server Develop 交付包", "",
        f"- 需求：{run.get('requirement')}",
        f"- 结论：评审 `{review.get('verdict')}`，发布前测试 `{test.get('verdict')}`",
        f"- 开发子 Agent：{(run.get('call_graph') or {}).get('developer_agents', 0)} 个",
        f"- 开发方式：`{run.get('developer_kind')}`"
        + (f"（session `{run.get('session_id')}`）" if run.get("session_id") else ""),
        f"- 轮次：{len(run.get('rounds') or [])} / {run.get('max_rounds')}",
        f"- 生成时间：{run.get('finished_at') or _now_iso()}", "",
        "## 包内结构", "",
        "- `app/`：开发后的完整仓库（不含 `.git` 与缓存目录）；",
        "- `patch.diff`：相对基线的最终补丁；",
        "- `release_report.md`：发布报告；",
        "- `code_review.json`：最后一轮代码评审证据；",
        "- `release_test_report.md` / `.html` / `_summary.json`：发布前测试报告；",
        "- `call_graph.json` / `call_graph.md`：Supervisor → 开发子 Agent → 汇总 → "
        "评审/测试/发布的 DAG 调用图；",
        "- `pipeline_map.png` / `pipeline_map.json`：调用框架图（Pillow 可用时生成）；",
        "- `manifest.json`：补丁/报告/证据文件的 sha256 清单；",
        "- 本文件：使用说明。", "",
        "## 怎么用", "",
        "1. 解压这个压缩包；",
        "2. 进入 `app/`，按仓库自己的 README 启动或集成；",
        "3. 如果是 Python 项目，可以先跑 `python -m pytest` 复核测试；",
        "4. 需要 exe / APK 等特定平台产物时，在目标仓库接上项目自己的构建命令"
        "（例如 PyInstaller、Gradle），再把构建产物一起交付。", "",
        f"测试结果：{int(test.get('passed') or 0)} passed / "
        f"{int(test.get('failed') or 0)} failed / {int(test.get('errors') or 0)} errors",
    ]
    return "\n".join(lines) + "\n"


def run_server_develop(
        *,
        requirement: str,
        source_repo: str,
        out_dir: str,
        max_rounds: int = 3,
        stage: str = "release",
        demo_edits: Optional[Iterable[Dict[str, Any]]] = None,
        ticket_id: str = "demo",
        developer_factory: Optional[Callable[[str, str], Any]] = None,
        provider: str = "deepseek-official",
        model: str = "deepseek-flash",
        permission_mode: str = "workspace-write",
        timeout_s: float = 900.0,
        dsh_home: Any = None,
        on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """执行一条 Server Develop 流程并返回完整运行记录。"""
    requirement = str(requirement or "").strip()
    if not requirement:
        return {"ok": False, "status": "error", "error": "需要开发需求",
                "rounds": [], "requirement": ""}
    try:
        max_rounds = int(max_rounds)
    except (TypeError, ValueError):
        max_rounds = 3
    max_rounds = max(MIN_ROUNDS, min(MAX_ROUNDS, max_rounds))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    work_repo = out / "repo"
    started = time.time()
    run: Dict[str, Any] = {
        "ok": False, "status": "preparing", "phase": "prepare",
        "requirement": requirement, "source_repo": str(Path(source_repo).expanduser()),
        "out_dir": str(out), "max_rounds": max_rounds, "stage": stage,
        "rounds": [], "started_at": _now_iso(), "finished_at": "",
        "developer_kind": "", "session_id": "", "error": "",
        "release": {}, "current_round": 0,
    }

    def emit() -> None:
        try:
            run["call_graph"] = GRAPH.build_call_graph(run)
            run["developer_agents"] = run["call_graph"].get("developer_agents", 0)
        except Exception:  # noqa: BLE001 - 图构建失败不能打断开发
            pass
        if on_update is not None:
            try:
                on_update(json.loads(json.dumps(run, ensure_ascii=False)))
            except Exception:  # noqa: BLE001 - 页面更新失败不能打断开发
                pass

    emit()
    prep = prepare_repo(source_repo, str(work_repo))
    if not prep.get("ok"):
        run.update({"status": "error", "phase": "error",
                    "error": str(prep.get("error") or "准备仓库失败"),
                    "finished_at": _now_iso(), "elapsed_s": round(time.time() - started, 2)})
        emit()
        return run
    run["work_repo"] = prep["work_repo"]
    run["baseline_sha"] = str(prep.get("baseline_sha") or "")
    run.update({"status": "running", "phase": "starting"})
    emit()
    developer: Any = None
    graph_written = False
    try:
        if demo_edits is not None:
            developer = TicketDeveloper(demo_edits, repo_root=str(work_repo),
                                        out_dir=str(out), ticket_id=ticket_id)
        elif developer_factory is not None:
            developer = developer_factory(str(work_repo), str(out))
        else:
            developer = DSHDeveloper(
                str(work_repo), provider=provider, model=model,
                permission_mode=permission_mode, timeout_s=timeout_s,
                dsh_home=dsh_home)
        run["developer_kind"] = str(getattr(developer, "kind", "custom"))
        started_dev = developer.start() if hasattr(developer, "start") else {"ok": True}
        if isinstance(started_dev, dict) and not started_dev.get("ok", True):
            run.update({"status": "error", "phase": "error",
                        "error": "启动开发会话失败：" + str(started_dev.get("error") or ""),
                        "finished_at": _now_iso(),
                        "elapsed_s": round(time.time() - started, 2)})
            emit()
            return run
        if isinstance(started_dev, dict):
            run["session_id"] = str(started_dev.get("session_id") or "")
        passed = False
        feedback = ""
        for round_no in range(1, max_rounds + 1):
            round_dir = out / "rounds" / str(round_no)
            round_dir.mkdir(parents=True, exist_ok=True)
            run.update({"current_round": round_no, "phase": "develop",
                        "status": "running"})
            emit()
            dev_res = developer.fix(requirement=requirement, feedback=feedback,
                                    round_no=round_no, max_rounds=max_rounds)
            dev_res = dict(dev_res or {})
            changes = changed_files(work_repo)
            dev_record = {
                "ok": bool(dev_res.get("ok")),
                "summary": _short(dev_res.get("summary") or "", 4000),
                "error": str(dev_res.get("error") or ""),
                "detail": dev_res.get("detail"),
                "session_id": str(dev_res.get("session_id")
                                  or run.get("session_id") or ""),
                "root_session_id": str(dev_res.get("root_session_id")
                                       or run.get("session_id") or ""),
                "subagents": dev_res.get("subagents") or {
                    "started": [], "finished": []},
                "direct_developer_agents": int(
                    dev_res.get("direct_developer_agents") or 0),
                "changed_files": changes,
                "method": run.get("developer_kind"),
            }
            if dev_record["session_id"] and not run.get("session_id"):
                run["session_id"] = dev_record["session_id"]
            round_rec: Dict[str, Any] = {"round": round_no, "dev": dev_record,
                                         "review": {}, "test": {}, "passed": False,
                                         "feedback": ""}
            run["rounds"].append(round_rec)
            (round_dir / "dev.json").write_text(
                json.dumps(dev_record, ensure_ascii=False, indent=2), encoding="utf-8")
            if not dev_record["ok"]:
                round_rec["decision"] = "dev_failed"
                round_rec["feedback"] = dev_record["error"] or "开发失败"
                run.update({"status": "failed", "error": dev_record["error"]
                            or "开发失败"})
                emit()
                break
            if not changes:
                round_rec["decision"] = "no_changes"
                round_rec["feedback"] = "开发没有产生任何文件改动"
                run.update({"status": "failed", "error": "开发没有产生任何文件改动"})
                emit()
                break
            run["phase"] = "review"
            emit()
            review = _review(work_repo, round_dir,
                             str(run.get("baseline_sha") or ""))
            round_rec["review"] = review
            run["phase"] = "test"
            emit()
            test = _test(work_repo, round_dir, stage)
            round_rec["test"] = test
            passed = bool(review.get("ok") and test.get("ok"))
            round_rec["passed"] = passed
            if passed:
                round_rec["decision"] = "pass"
                run["phase"] = "publish"
                emit()
                break
            round_rec["decision"] = "rework"
            feedback = _feedback(round_no, review, test)
            round_rec["feedback"] = feedback
            run["phase"] = "rework"
            emit()
            # 把本轮结束状态提交为下一轮基线。否则返工把文件改回原样时，
            # 相对初始基线的累计差异为空，会被误判「开发没有产生任何文件改动」
            # （#199 合入后 test_rework_loop 即因此挂掉）。commit 失败不阻断流程。
            _git(work_repo, "add", "-A")
            _git(work_repo, "commit", "-q", "-m",
                 f"server-develop: round {round_no} checkpoint")
        if passed:
            run.update({"ok": True, "status": "publishing", "phase": "publish"})
            graph_info = GRAPH.write_call_graph(run, str(out))
            run["graph_artifacts"] = {k: v for k, v in graph_info.items()
                                      if k != "graph"}
            run["call_graph"] = graph_info["graph"]
            graph_written = True
            emit()
            # 图文件已经就绪，_publish 会把它们一起放进发布包。
            graph_written = False
            release = _publish(work_repo, out, run)
            run.update({"ok": True, "status": "published", "phase": "done",
                        "release": release})
            graph_written = True
        else:
            if not run.get("error"):
                run["error"] = ("评审/测试在 %d 轮内仍未通过" % max_rounds)
            run.update({"status": "failed", "phase": "done",
                        "ok": False})
            graph_info = GRAPH.write_call_graph(run, str(out))
            run["graph_artifacts"] = {k: v for k, v in graph_info.items()
                                      if k != "graph"}
            run["call_graph"] = graph_info["graph"]
            graph_written = True
    except Exception as exc:  # noqa: BLE001 - 流程异常要落成页面可见的错误
        run.update({"status": "error", "phase": "error",
                    "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        if developer is not None and hasattr(developer, "close"):
            try:
                developer.close()
            except Exception:  # noqa: BLE001
                pass
    if not graph_written:
        try:
            graph_info = GRAPH.write_call_graph(run, str(out))
            run["graph_artifacts"] = {k: v for k, v in graph_info.items()
                                      if k != "graph"}
            run["call_graph"] = graph_info["graph"]
        except Exception:  # noqa: BLE001 - 图失败不能覆盖原始错误
            pass
    run["finished_at"] = _now_iso()
    run["elapsed_s"] = round(time.time() - started, 2)
    if not run.get("ok") and not run.get("error"):
        run["error"] = "流程结束但未通过评审与测试"
    emit()
    return run


__all__ = ["run_server_develop", "prepare_repo", "changed_files",
           "DSHDeveloper", "TicketDeveloper", "MAX_ROUNDS", "MIN_ROUNDS"]
