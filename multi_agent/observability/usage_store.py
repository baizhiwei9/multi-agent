"""跨进程的模型用量账本：每次模型调用追加一行，按天/时段汇总。

框架原有的 ``UsageLedger`` 只活在一次运行里，``RuntimeTrace`` 也只写本次进程的
文件；跨进程、跨任务的每日花费没有地方累计。这里补一层**只追加的 JSONL 账本**：

    $MULTI_AGENT_USAGE_DIR/usage-YYYY-MM-DD.jsonl

默认写到 ``~/.cache/multi-agent/usage/``。每次 ``llm/chat`` 通过
``observability.cost.UsageLedger`` 的同口径记一行（``prompt_head`` /
``response_head`` 不落盘，避免把新闻正文、密钥或用户输入写进账本）。

费用口径复用 ``UsageLedger.summary()``：端点回包里的真实 usage ×
``config/llm.json`` 的每百万 token 单价；没回 usage 的调用只计次数、不计钱；
未定价模型按 0 计并标出来。

外部检索服务如果不经过框架的 ``llm/chat``，可以用 CLI 上报：

    python -m multi_agent.observability.usage_store record \
        --model THUDM/GLM-4-9B-0414 --caller news-search \
        --prompt-tokens 1200 --completion-tokens 80
"""
from __future__ import annotations

import argparse
import json
import os
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

from .cost import UsageLedger, currency

_LOCK = threading.RLock()
_TOKEN_KEYS = ("prompt_tokens", "completion_tokens", "cached_tokens",
               "cache_miss_tokens")


def _disabled() -> bool:
    return str(os.environ.get("MULTI_AGENT_USAGE_DISABLE") or "").strip().lower() \
        in ("1", "true", "yes", "on")


def usage_dir() -> Path:
    raw = os.environ.get("MULTI_AGENT_USAGE_DIR")
    if raw:
        return Path(raw).expanduser()
    # 面板与 AK worker 是不同进程、不同 cwd，但必须读同一本账。默认优先放在
    # 框架 checkout 的同级工作区（$WORKSPACE/.multi-agent/usage）：
    # 1) 沙箱只允许写工作区，写 $HOME/.cache 会静默失败（worker 花费全丢）；
    # 2) 由模块路径推导，不依赖 cwd，面板/worker 会落到同一个目录。
    try:
        repo_root = Path(__file__).resolve().parents[2]
        workspace = repo_root.parent
        if workspace.is_dir():
            return workspace / ".multi-agent" / "usage"
    except (IndexError, OSError):
        pass
    return Path.home() / ".cache" / "multi-agent" / "usage"


def _to_local(value: Any) -> datetime:
    """事件时间戳 → 带本地时区的 datetime；认不出就用现在。"""
    if isinstance(value, datetime):
        return value.astimezone() if value.tzinfo else value.replace(tzinfo=datetime.now().astimezone().tzinfo)
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000.0 if float(value) > 1e11 else float(value)
        return datetime.fromtimestamp(seconds).astimezone()
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
            return parsed.astimezone() if parsed.tzinfo else parsed.replace(
                tzinfo=datetime.now().astimezone().tzinfo)
        except ValueError:
            pass
    return datetime.now().astimezone()


def _day_file(day: date, root: Optional[Path] = None) -> Path:
    return (root or usage_dir()) / f"usage-{day.isoformat()}.jsonl"


@contextmanager
def _file_lock(path: Path):
    """跨进程追加锁；Windows 没有 fcntl 时仍靠 O_APPEND 的单行写入。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    handle = open(lock_path, "a", encoding="utf-8")
    try:
        try:
            import fcntl
        except Exception:  # noqa: BLE001
            fcntl = None  # type: ignore[assignment]
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _clean_usage(value: Any) -> Dict[str, int]:
    raw = value if isinstance(value, dict) else {}
    out: Dict[str, int] = {}
    for key in _TOKEN_KEYS:
        if key in raw:
            try:
                out[key] = int(raw.get(key) or 0)
            except (TypeError, ValueError):
                out[key] = 0
    if raw.get("model"):
        out["model"] = str(raw.get("model"))
    return out


def record(event: Any, *, root: Optional[Path] = None,
           when: Any = None) -> Optional[str]:
    """记一次模型调用；返回追加到的文件路径。失败不抛，不能拖垮模型调用。"""
    if _disabled() or not isinstance(event, dict):
        return None
    at = _to_local(when or event.get("ts"))
    usage = _clean_usage(event.get("usage"))
    rec = {
        "ts": at.isoformat(timespec="seconds"),
        "model": str(event.get("model") or usage.get("model") or "").strip(),
        "profile": str(event.get("profile") or "").strip(),
        "caller": str(event.get("caller") or "").strip(),
        "backend": str(event.get("backend") or "").strip(),
        "ok": bool(event.get("ok", True)),
        "degraded": bool(event.get("degraded", False)),
        "usage": usage,
    }
    # 调用发生在哪个任务/角色/轮次：由 usage_context 注入，面板据此按轮次算账。
    for key in ("task_id", "agent_id", "capability", "action", "round", "app"):
        value = str(event.get(key) or "").strip()
        if value:
            rec[key] = value
    if event.get("elapsed_s") is not None:
        try:
            rec["elapsed_s"] = float(event.get("elapsed_s") or 0)
        except (TypeError, ValueError):
            pass
    path = _day_file(at.date(), root)
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with _LOCK:
            with _file_lock(path):
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line)
        return str(path)
    except Exception:  # noqa: BLE001 - 记账失败不影响调用
        return None


def _iter_file(path: Path) -> Iterator[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def _has_tokens(usage: Any) -> bool:
    return isinstance(usage, dict) and any(
        int(usage.get(k) or 0) for k in _TOKEN_KEYS)


def summarize_events(events: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """把事件按模型汇总，并保留调用次数/无 usage/失败/调用方分布。"""
    ledger = UsageLedger()
    rows = list(events)
    profiles: Counter = Counter()
    callers: Counter = Counter()
    metered = failed = degraded = 0
    for ev in rows:
        usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        model = str(ev.get("model") or usage.get("model") or "").strip()
        caller = str(ev.get("caller") or "").strip()
        profile = str(ev.get("profile") or "").strip()
        if caller:
            callers[caller] += 1
        if profile:
            profiles[profile] += 1
        if _has_tokens(usage):
            metered += 1
            ledger.add(caller, usage, model=model)
        if not ev.get("ok", True):
            failed += 1
        if ev.get("degraded"):
            degraded += 1
    summary = ledger.summary()
    summary.update({
        "events": len(rows),
        "metered": metered,
        "unmetered": len(rows) - metered,
        "failed": failed,
        "degraded": degraded,
        "profiles": dict(profiles),
        "callers": dict(callers),
    })
    # ledger 的 calls 只是「有 usage 的调用数」；events 是真实调用次数
    summary["calls"] = metered
    return summary


def daily_summary(day: Optional[date] = None, *, root: Optional[Path] = None) -> Dict[str, Any]:
    """某一天（本地时区）的用量汇总。"""
    target = day or datetime.now().astimezone().date()
    start = datetime.combine(target, dtime.min).astimezone()
    return range_summary(start, start + timedelta(days=1), root=root)


def range_summary(start: datetime, end: datetime, *, root: Optional[Path] = None) -> Dict[str, Any]:
    """一个左闭右开时段内的用量汇总。"""
    start = start.astimezone()
    end = end.astimezone()
    if end <= start:
        return summarize_events([])
    rows = events_between(start, end, root=root)
    out = summarize_events(rows)
    out["since"] = start.isoformat(timespec="seconds")
    out["until"] = end.isoformat(timespec="seconds")
    return out


def events_between(start: datetime, end: datetime, *,
                   root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """一个左闭右开时段内的原始事件（按天文件扫描）。"""
    start = start.astimezone()
    end = end.astimezone()
    if end <= start:
        return []
    rows: List[Dict[str, Any]] = []
    cursor = start.date()
    last = (end - timedelta(microseconds=1)).date()
    while cursor <= last:
        for rec in _iter_file(_day_file(cursor, root)):
            at = _to_local(rec.get("ts"))
            if start <= at < end:
                rows.append(rec)
        cursor += timedelta(days=1)
    return rows


def last_hours_summary(hours: float = 24, *, now: Optional[datetime] = None,
                       root: Optional[Path] = None) -> Dict[str, Any]:
    now = (now or datetime.now()).astimezone()
    return range_summary(now - timedelta(hours=float(hours)), now, root=root)


def _money(value: float, code: str) -> str:
    prefix = "¥" if code == "CNY" else f"{code} "
    return f"{prefix}{float(value or 0):.4f}"


def format_markdown(summary: Dict[str, Any], *, title: str = "模型花费（估算）",
                    note: str = "") -> List[str]:
    """把汇总结果渲染成报告里可直接拼的 Markdown 行。"""
    lines = [f"## {title}", ""]
    events = int(summary.get("events") or 0)
    if events == 0:
        lines.append("- 本时段没有模型调用记录（费用 0）。")
        if note:
            lines += ["", note]
        return lines
    code = str(summary.get("currency") or "CNY")
    lines.append(
        f"- 合计：**{_money(summary.get('total'), code)}**"
        f"（{events} 次调用，{summary.get('metered', 0)} 次有 usage，"
        f"{summary.get('unmetered', 0)} 次未计量）")
    if summary.get("failed"):
        lines.append(f"- 失败调用：{summary['failed']} 次"
                     + (f"，降级：{summary['degraded']} 次" if summary.get("degraded") else ""))
    rows = summary.get("rows") or []
    if rows:
        lines += ["", "| 模型 | 调用方 | 输入 | 缓存 | 输出 | 费用 |",
                  "|---|---|---|---|---|---|"]
        for row in rows:
            who = "、".join(row.get("callers") or []) or "-"
            lines.append(
                f"| {row.get('model') or '-'} | {who} | {int(row.get('prompt') or 0)} | "
                f"{int(row.get('cached') or 0)} | {int(row.get('completion') or 0)} | "
                f"{_money(row.get('cost'), code)} |")
        missing = [str(x) for x in (summary.get("missing") or [])]
        if missing:
            lines.append(f"- 未定价模型（按 0 计）：{'、'.join(missing)}")
    else:
        lines.append("- 有调用但没有可计量的 usage（端点未回 token 数）。")
    lines += ["", "费用按 `config/llm.json` 单价估算，非供应商账单；"
              "未定价模型按 0 计。"]
    if note:
        lines += ["", note]
    return lines


def _main_summary(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser() if args.root else None
    if args.hours is not None:
        summary = last_hours_summary(args.hours, root=root)
    else:
        day = date.fromisoformat(args.date) if args.date else datetime.now().astimezone().date()
        summary = daily_summary(day, root=root)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    else:
        print("\n".join(format_markdown(summary)))
    return 0


def _main_record(args: argparse.Namespace) -> int:
    event = {
        "model": args.model,
        "caller": args.caller,
        "profile": args.profile,
        "usage": {
            "prompt_tokens": int(args.prompt_tokens or 0),
            "completion_tokens": int(args.completion_tokens or 0),
            "cached_tokens": int(args.cached_tokens or 0),
        },
        "ok": not args.failed,
        "ts": args.ts,
    }
    path = record(event, root=Path(args.root).expanduser() if args.root else None)
    print(json.dumps({"ok": bool(path), "path": path}, ensure_ascii=False))
    return 0 if path else 1


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(argv if argv is not None else os.sys.argv[1:])
    if raw and raw[0] == "record":
        ap = argparse.ArgumentParser(prog="python -m multi_agent.observability.usage_store record")
        ap.add_argument("--model", required=True)
        ap.add_argument("--caller", default="")
        ap.add_argument("--profile", default="")
        ap.add_argument("--prompt-tokens", type=int, default=0)
        ap.add_argument("--completion-tokens", type=int, default=0)
        ap.add_argument("--cached-tokens", type=int, default=0)
        ap.add_argument("--ts", default=None, help="ISO 时间；默认现在")
        ap.add_argument("--failed", action="store_true")
        ap.add_argument("--root", default=None)
        return _main_record(ap.parse_args(raw[1:]))
    ap = argparse.ArgumentParser(prog="python -m multi_agent.observability.usage_store")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD；默认今天")
    ap.add_argument("--hours", type=float, default=None, help="改为汇总最近 N 小时")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", default=None)
    return _main_summary(ap.parse_args(raw))


if __name__ == "__main__":
    raise SystemExit(main())
