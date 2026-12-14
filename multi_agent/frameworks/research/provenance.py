"""来源闸：先证明"研究对象是拉下来的那一份"，再允许规划。

这次事故的第一因不是目标写错，而是**没有绑定来源**：
用旧快照里的相似名字（tda_spd）顶替了真正任务（industry_rotation_dynamic）。
本模块把"仓库 / commit / task key / task title"变成硬条件。
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class SourceRecord:
    repo_path: str = ""
    commit: str = ""
    task_key: str = ""
    task_title: str = ""
    pulled_at: str = ""


def _git_head(repo: str) -> str:
    try:
        out = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def find_tasks(repo: str) -> Dict[str, Dict[str, Any]]:
    """扫仓库里的 task.json（key → {title, path}）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for fp in glob.glob(os.path.join(repo, "**", "task.json"), recursive=True):
        try:
            d = json.load(open(fp, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        key = str(d.get("key") or "").strip()
        if key:
            out[key] = {"title": str(d.get("title") or ""), "path": fp}
    return out


def check_source(rec: SourceRecord, *,
                 expected_title: Optional[Sequence[str]] = None,
                 require_head_match: bool = True) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []

    def add(code: str, msg: str, sev: str = "error") -> None:
        findings.append({"code": code, "severity": sev, "message": msg})

    if not rec.repo_path or not os.path.isdir(rec.repo_path):
        add("no_repo", f"没有可用的仓库目录：{rec.repo_path!r}")
        return {"ok": False, "findings": findings}
    git_marker = os.path.join(rec.repo_path, ".git")
    if not (os.path.isdir(git_marker) or os.path.isfile(git_marker)):
        add("not_a_repo", f"{rec.repo_path} 不是 git 仓库（旧快照/压缩包）")
    if not rec.commit:
        add("no_commit", "没有记录 commit，无法证明跑的是哪一版")
    else:
        head = _git_head(rec.repo_path)
        if head and require_head_match and not head.startswith(rec.commit):
            add("commit_mismatch", f"记录的 commit={rec.commit} 与当前 HEAD={head[:7]} 不一致")

    tasks = find_tasks(rec.repo_path)
    if not tasks:
        add("no_task_json", "仓库里没找到任何 task.json，无法按任务绑定")
    else:
        if not rec.task_key:
            add("no_task_key", "没有绑定 task key（只按关键词/目录猜）")
        elif rec.task_key not in tasks:
            add("task_not_found", f"task key {rec.task_key!r} 不在仓库里；"
                                  f"相近的有：{sorted(tasks)[:8]}")
        else:
            actual = tasks[rec.task_key]["title"]
            if rec.task_title and rec.task_title != actual:
                add("title_mismatch", f"记录标题 {rec.task_title!r} ≠ task.json {actual!r}")
            if expected_title:
                hits = [w for w in expected_title if w and w in actual]
                if not hits:
                    add("title_mismatch",
                        f"task {rec.task_key!r} 的标题 {actual!r} 不含 {list(expected_title)}："
                        "可能拿错了任务")
    return {"ok": not any(f["severity"] == "error" for f in findings),
            "findings": findings, "head": _git_head(rec.repo_path),
            "tasks": {k: v["title"] for k, v in tasks.items()}}
