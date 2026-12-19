"""项目级模型用量归属：每个项目只统计自己的，开发/其他单独一类。

- 项目自己的会话 = ``usage_presets`` 中的 DSH agent preset 会话，或项目定时任务
  （标题/提示词命中 ``usage_markers``）实际投递到的会话。
- 定时任务只认 target / deliveryHistory.targetSessionId；involvedSessionIds 是创建
  任务时的聊天会话，归开发/其他，不归项目。
- 不属于任何项目的会话（开发、QQ、standard、其他 preset）进 ``dev`` 桶，不计入任何项目。
- ``Project.usage_summary()`` 是父类入口；项目只需声明 ``usage_presets`` /
  ``usage_markers``。
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from . import dsh_usage

DEV = "dev"
DEV_LABEL = "开发/其他（不计入项目）"


def schedule_file() -> Path:
    raw = (os.environ.get("DSH_SCHEDULE_FILE")
           or os.environ.get("DSH_USAGE_SCHEDULE_FILE"))
    if raw:
        return Path(raw).expanduser()
    home = os.environ.get("DSH_HOME")
    if home:
        return Path(home).expanduser() / "storages" / "schedule.json"
    return dsh_usage.sessions_dir().parent / "storages" / "schedule.json"


def schedule_targets_by_text() -> List[Tuple[str, List[str]]]:
    """Return (task title+prompt, target session ids) for every DSH schedule task."""
    try:
        data = json.loads(schedule_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    tasks = ((data.get("tables") or {}).get("tasks") or {})
    items = tasks.values() if isinstance(tasks, dict) else tasks
    out: List[Tuple[str, List[str]]] = []
    for task in items:
        if not isinstance(task, dict):
            continue
        rec = task.get("record") if isinstance(task.get("record"), dict) else {}
        hay = f"{rec.get('title') or ''}\n{rec.get('prompt') or ''}"
        ids = set()
        target = task.get("target")
        if isinstance(target, dict) and target.get("sessionId"):
            ids.add(str(target["sessionId"]))
        history = ((task.get("deliveryHistory") or {}).get("records") or [])
        if isinstance(history, list):
            for item in history:
                if isinstance(item, dict) and item.get("targetSessionId"):
                    ids.add(str(item["targetSessionId"]))
        out.append((hay, sorted(ids)))
    return out


def project_session_ids(markers: Iterable[str]) -> List[str]:
    needles = [str(m).lower() for m in markers if str(m).strip()]
    if not needles:
        return []
    found = set()
    for hay, ids in schedule_targets_by_text():
        low = hay.lower()
        if any(needle in low for needle in needles):
            found.update(ids)
    return sorted(found)


def _scope(project: Any) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    return (tuple(getattr(project, "usage_presets", ()) or ()),
            tuple(getattr(project, "usage_markers", ()) or ()))


def project_usage(project: Any, since: datetime, until: datetime, *,
                  sessions: Optional[Path] = None,
                  node: Optional[str] = None) -> Dict[str, Any]:
    """本项目的 DSH 会话用量；不声明归属口径的项目返回 0。"""
    presets, markers = _scope(project)
    if not presets and not markers:
        return dsh_usage.summarize_rows([])
    raw = dsh_usage.collect_sessions(since, until, sessions=sessions, node=node)
    if raw.get("error"):
        return {"error": raw["error"]}
    targets = set(project_session_ids(markers))
    preset_set = set(presets)
    rows = [row for row in raw.get("rows") or []
            if isinstance(row, dict)
            and (str(row.get("preset") or "") in preset_set
                 or str(row.get("session_id") or "") in targets)]
    return dsh_usage.summarize_rows(rows)


def session_project_map(projects: Sequence[Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for project in projects:
        _, markers = _scope(project)
        name = str(getattr(project, "name", "") or "")
        for sid in project_session_ids(markers):
            out.setdefault(sid, name)
    return out


def preset_project_map(projects: Sequence[Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for project in projects:
        presets, _ = _scope(project)
        name = str(getattr(project, "name", "") or "")
        for preset in presets:
            out.setdefault(str(preset), name)
    return out


def usage_by_project(projects: Sequence[Any], since: datetime, until: datetime, *,
                     sessions: Optional[Path] = None,
                     node: Optional[str] = None) -> Dict[str, Any]:
    """一次扫描，按项目拆分；未归属任何项目的会话进 dev 桶。"""
    raw = dsh_usage.collect_sessions(since, until, sessions=sessions, node=node)
    if raw.get("error"):
        return {"error": raw["error"], "projects": {},
                "dev": dsh_usage.summarize_rows([])}
    smap = session_project_map(projects)
    pmap = preset_project_map(projects)
    names = [str(getattr(p, "name", "") or "") for p in projects]
    buckets: Dict[str, List[Dict[str, Any]]] = {name: [] for name in names}
    buckets[DEV] = []
    for row in raw.get("rows") or []:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("session_id") or "")
        preset = str(row.get("preset") or "")
        key = smap.get(sid) or pmap.get(preset) or DEV
        buckets.setdefault(key, []).append(row)
    return {
        "projects": {name: dsh_usage.summarize_rows(buckets.get(name, []))
                     for name in names},
        "dev": dsh_usage.summarize_rows(buckets[DEV]),
        "files_scanned": raw.get("files_scanned", 0),
        "files_skipped": raw.get("files_skipped", 0),
        "errors": raw.get("errors") or [],
    }


def _all_projects() -> List[Any]:
    from ..projects import REGISTRY
    return REGISTRY.all()


def _day_window(day: Optional[str], tz_name: Optional[str]) -> Tuple[datetime, datetime]:
    zone = ZoneInfo(tz_name) if tz_name else datetime.now().astimezone().tzinfo
    target = (datetime.fromisoformat(day).date() if day
              else datetime.now(zone).date())
    start = datetime.combine(target, dtime.min).replace(tzinfo=zone)
    return start, start + timedelta(days=1)


def _fmt_row(label: str, summary: Dict[str, Any]) -> str:
    rows = [r for r in (summary.get("rows") or []) if isinstance(r, dict)]
    calls = int(summary.get("events") or summary.get("calls") or 0)
    prompt = sum(int(r.get("prompt") or 0) for r in rows)
    cached = sum(int(r.get("cached") or 0) for r in rows)
    completion = sum(int(r.get("completion") or 0) for r in rows)
    return (f"| {label} | {calls:,} | {prompt:,} | {cached:,} | "
            f"{completion:,} | ¥{float(summary.get('total') or 0):.4f} |")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m multi_agent.observability.project_usage")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")
    ap.add_argument("--tz", default=os.environ.get("MULTI_AGENT_TZ") or None,
                    help="时区（默认本地时区）")
    ap.add_argument("--sessions", default=None, help="覆盖 DSH sessions 目录")
    ap.add_argument("--all-projects", action="store_true",
                    help="列出所有登记项目（默认只列声明了归属口径或有用量的）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    start, end = _day_window(args.date, args.tz)
    projects = _all_projects()
    data = usage_by_project(projects, start, end, sessions=args.sessions)
    if args.json:
        print(json.dumps({"since": start.isoformat(), "until": end.isoformat(),
                          **data}, ensure_ascii=False, indent=2))
        return 0 if not data.get("error") else 1
    if data.get("error"):
        print(f"[project_usage] {data['error']}")
        return 1
    print(f"## 模型花费（按项目，{start.date().isoformat()} 全天，估算）\n")
    print("| 项目 | 调用 | 输入 | 缓存 | 输出 | 费用 |")
    print("|---|---|---|---|---|---|")
    shown = []
    for project in projects:
        name = str(getattr(project, "name", "") or "")
        summary = data["projects"].get(name, {})
        if args.all_projects or _scope(project)[0] or _scope(project)[1] \
                or int(summary.get("events") or 0):
            shown.append((name, summary))
    shown.sort(key=lambda item: float(item[1].get("total") or 0), reverse=True)
    for name, summary in shown:
        print(_fmt_row(name, summary))
    print(_fmt_row(DEV_LABEL, data["dev"]))
    print("\n- 项目只统计自己的 preset 会话 + 自己定时任务的目标会话；"
          "开发/QQ/其他会话归「开发/其他」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
