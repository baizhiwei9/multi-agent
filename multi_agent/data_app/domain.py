"""Data-app domain contracts.

A domain = one deterministic collector + one declarative UI spec. Collectors
never call an LLM; AI (review/valuation) is an optional downstream stage whose
calls are booked in the shared LLM cost ledger.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

__all__ = [
    "EntrySpec", "DomainSpec", "register_domain", "get_domain",
    "has_domain", "list_domains", "RESERVED_KEYS",
]

RESERVED_KEYS = ("name", "title", "description", "entries", "collector",
                 "schedule", "daily_budget", "currency", "tables",
                 "report_glob", "store_key")


@dataclass(frozen=True)
class EntrySpec:
    id: str
    title: str
    kind: str = "query"          # target / company / disease / news / daily
    params: Tuple[str, ...] = ()


@dataclass(frozen=True)
class DomainSpec:
    name: str
    title: str
    description: str = ""
    entries: Tuple[EntrySpec, ...] = ()
    collector: Optional[Callable[[Dict[str, Any]], Any]] = None
    schedule: str = ""           # cron-like text, empty = manual only
    daily_budget: float = 0.0    # CNY/day for AI stages; 0 = no budget guard
    currency: str = "CNY"
    tables: Tuple[str, ...] = ()
    report_glob: str = ""
    store_key: str = "item_key"  # idempotent key field for collectors


_REGISTRY: Dict[str, DomainSpec] = {}


def register_domain(spec: DomainSpec, replace: bool = False) -> DomainSpec:
    if not spec.name or not spec.name.replace("_", "").replace("-", "").isalnum():
        raise ValueError(f"invalid domain name: {spec.name!r}")
    if spec.name in _REGISTRY and not replace:
        raise ValueError(f"domain already registered: {spec.name}")
    _REGISTRY[spec.name] = spec
    return spec


def get_domain(name: str) -> DomainSpec:
    try:
        return _REGISTRY[name]
    except KeyError:
        known = ", ".join(sorted(_REGISTRY)) or "(none)"
        raise KeyError(f"unknown domain {name!r}; registered: {known}")


def has_domain(name: str) -> bool:
    return name in _REGISTRY


def list_domains() -> List[DomainSpec]:
    return [ _REGISTRY[k] for k in sorted(_REGISTRY) ]


def domain_dict(spec: DomainSpec) -> Dict[str, Any]:
    return {
        "name": spec.name,
        "title": spec.title,
        "description": spec.description,
        "entries": [{"id": e.id, "title": e.title, "kind": e.kind,
                     "params": list(e.params)} for e in spec.entries],
        "schedule": spec.schedule,
        "daily_budget": spec.daily_budget,
        "currency": spec.currency,
        "tables": list(spec.tables),
        "report_glob": spec.report_glob,
    }
