"""Data-app framework under multi-agent.

Two hosts, one core:
  - standalone: `python -m multi_agent.data_app serve` / `run ...`
  - plugin:     a DSH sidebar Host API calls the same HTTP endpoints

Each data domain (stock news, futures, med-ci, ...) supplies its own collector
(fetch -> filter -> normalize -> store) and a DomainSpec. Collectors are
deterministic and free; AI review/verification/valuation calls are booked in
LLMCostLedger and shown in the daily report with a budget guard.
"""
from __future__ import annotations

from .collector import (Collector, CollectorResult, CommandCollector,
                        FunctionCollector, dict_key, item_key)
from .domain import (DomainSpec, EntrySpec, domain_dict, get_domain,
                     has_domain, list_domains, register_domain)
from .ledger import LLMCostLedger, register_price, today_utc
from .runs import RunStore
from .server import DataAppServer, make_handler

__all__ = [
    "EntrySpec", "DomainSpec", "register_domain", "get_domain", "has_domain",
    "list_domains", "domain_dict", "Collector", "CollectorResult",
    "FunctionCollector", "CommandCollector", "item_key", "dict_key",
    "LLMCostLedger", "register_price", "today_utc", "RunStore",
    "DataAppServer", "make_handler", "load_builtin_domains",
]


def load_builtin_domains() -> None:
    from .adapters import register_builtin
    register_builtin()
