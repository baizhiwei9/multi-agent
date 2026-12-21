"""Built-in domain adapters. Paths come from env; nothing is session-hard-coded."""
from __future__ import annotations

import os
import shlex
import sys
from typing import Any, Dict

from .collector import CommandCollector, CollectorResult
from .domain import DomainSpec, EntrySpec, has_domain, register_domain

__all__ = ["register_builtin"]

_DONE = False


def _default_agents_root() -> str:
    return (os.environ.get("AGENTS_UTILITY_PATH")
            or "/data/dsh/home/.dsh-qqbot/workspace/repos/ak-agents-utility")


def _add(spec: DomainSpec) -> None:
    if not has_domain(spec.name):
        register_domain(spec)


def _med_collector(params: Dict[str, Any]):
    cmd = (os.environ.get("MED_COLLECTOR_CMD") or "").strip()
    if cmd:
        col = CommandCollector(
            "med", shlex.split(cmd),
            cwd=os.environ.get("MED_COLLECTOR_CWD") or None,
            json_keys=("items", "events", "results", "data"))
        return col.run(params)
    try:
        from ak_data.med import run_entry  # type: ignore
    except Exception as exc:  # keep the failure visible to the page/run record
        raise RuntimeError(
            "med collector is not configured: set MED_COLLECTOR_CMD or install "
            f"ak_data.med ({type(exc).__name__}: {exc})")
    return run_entry(params)


def _news_watch_collector(name: str, cwd: str):
    def _run(params: Dict[str, Any]):
        col = CommandCollector(
            name, [sys.executable, "-m", "scripts.news_watch", "--json"],
            cwd=cwd, json_keys=("events", "items", "hits"))
        return col.run(params)
    return _run


def _balanceai_collector(params: Dict[str, Any]):
    root = _default_agents_root()
    col = CommandCollector(
        "balanceai", ["bash", os.path.join(root, "BalanceAI", "run_report.sh"),
                      "--ensure", "--no-print"],
        cwd=root, json_keys=("items", "events", "reports"))
    return col.run(params)


def register_builtin() -> None:
    """Register the reference domains once. Collectors are lazy: registering a
    domain never runs its collector."""
    global _DONE
    if _DONE:
        return
    _DONE = True
    root = _default_agents_root()

    _add(DomainSpec(
        name="med",
        title="医药竞品情报 (med-ci)",
        description="靶点竞品 / 公司管线与估值 / 疾病竞争格局；采集确定性落 AK Data，AI 只做评审、验证、裁决和估值。",
        entries=(EntrySpec("target", "靶点竞品分析", "target", ("target", "indication", "region", "window")),
                 EntrySpec("company", "公司管线与估值", "company", ("company", "pipeline")),
                 EntrySpec("disease", "疾病竞争格局", "disease", ("disease", "line"))),
        collector=_med_collector,
        daily_budget=float(os.environ.get("MED_DAILY_BUDGET", "0") or 0),
        tables=("med_asset", "med_evidence", "med_claim", "med_verdict", "med_snapshot",
                "med_company", "med_company_valuation", "med_valuation", "med_matrix", "med_run"),
        report_glob="report/{entry}_{target}_{date}/"))

    stock_dir = os.path.join(root, "debate_stock")
    if os.path.isdir(stock_dir):
        _add(DomainSpec(
            name="debate_stock",
            title="Debate Stock / MATT 新闻采集",
            description="A 股日报与常驻新闻采集官（零 token 抓取+过滤；AI 阶段按账本计费）。",
            entries=(EntrySpec("news", "常驻新闻采集", "news", ("hours", "full")),
                     EntrySpec("daily", "A 股日报", "daily", ())),
            collector=_news_watch_collector("debate_stock", stock_dir),
            schedule="*/10 * * * *",
            tables=("data_matt",)))

    if os.path.isfile(os.path.join(root, "BalanceAI", "run_report.sh")):
        _add(DomainSpec(
            name="balanceai",
            title="BalanceAI 每日供需日报",
            description="供需平衡表 + 当日事件/价格区间 + 模型费用。",
            entries=(EntrySpec("daily", "每日供需日报", "daily", ()),),
            collector=_balanceai_collector,
            schedule="30 23 * * *",
            tables=("BalanceAI",)))
