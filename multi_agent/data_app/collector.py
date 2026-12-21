"""Deterministic collectors: fetch -> filter -> normalize -> store.

No LLM calls happen here. Each domain supplies its own fetch/filter/normalize/
store; concurrent store implementations must use the database lock + idempotent
keys (the framework only provides the helpers, not a fake store).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

__all__ = ["CollectorResult", "Collector", "FunctionCollector",
           "CommandCollector", "dict_key"]


def item_key(item: Dict[str, Any], keys: Optional[Iterable[str]] = None) -> str:
    payload = {k: item.get(k) for k in keys} if keys else item
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def dict_key(item: Dict[str, Any]) -> str:
    """Default idempotent key for a normalized item (the domain's key field
    wins when the caller passes it explicitly)."""
    for k in ("id", "uid", "key", "evidence_id", "claim_id", "url"):
        if item.get(k):
            return str(item[k])
    return item_key(item)


@dataclass
class CollectorResult:
    domain: str
    fetched: int = 0
    kept: int = 0
    stored: int = 0
    items: List[Dict[str, Any]] = field(default_factory=list)
    elapsed_ms: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    def as_dict(self) -> Dict[str, Any]:
        return {
            "domain": self.domain, "ok": self.ok,
            "fetched": self.fetched, "kept": self.kept,
            "stored": self.stored, "elapsed_ms": self.elapsed_ms,
            "error": self.error, "items": self.items,
        }


class Collector:
    name = "collector"

    def fetch(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return []

    def filter(self, items: List[Dict[str, Any]],
               params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return list(items)

    def normalize(self, items: List[Dict[str, Any]],
                  params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [dict(i) for i in items if isinstance(i, dict)]

    def store(self, items: List[Dict[str, Any]],
              params: Dict[str, Any]) -> int:
        return len(items)

    def run(self, params: Optional[Dict[str, Any]] = None) -> CollectorResult:
        params = dict(params or {})
        t0 = time.time()
        res = CollectorResult(domain=self.name)
        try:
            raw = list(self.fetch(params) or [])
            res.fetched = len(raw)
            kept = list(self.filter(raw, params) or [])
            res.kept = len(kept)
            items = list(self.normalize(kept, params) or [])
            res.items = items
            if items:
                res.stored = int(self.store(items, params) or 0)
        except Exception as exc:  # collector failures are data, not crashes
            res.error = f"{type(exc).__name__}: {exc}"
        res.elapsed_ms = int((time.time() - t0) * 1000)
        return res


class FunctionCollector(Collector):
    def __init__(self, name: str,
                 fetch: Callable[[Dict[str, Any]], Iterable[Dict[str, Any]]],
                 filter: Optional[Callable[[List[Dict[str, Any]], Dict[str, Any]], Iterable[Dict[str, Any]]]] = None,
                 normalize: Optional[Callable[[List[Dict[str, Any]], Dict[str, Any]], Iterable[Dict[str, Any]]]] = None,
                 store: Optional[Callable[[List[Dict[str, Any]], Dict[str, Any]], int]] = None):
        self.name = name
        self._fetch = fetch
        self._filter = filter
        self._normalize = normalize
        self._store = store

    def fetch(self, params):
        return list(self._fetch(params) or [])

    def filter(self, items, params):
        return list(self._filter(items, params) or []) if self._filter else list(items)

    def normalize(self, items, params):
        return list(self._normalize(items, params) or []) if self._normalize else super().normalize(items, params)

    def store(self, items, params):
        return int(self._store(items, params) or 0) if self._store else super().store(items, params)


class CommandCollector(Collector):
    """Wrap an existing collector process (BalanceAI run_report.sh, MATT
    news_watch.py, med scraper, ...). Only stdout JSON is consumed; a non-zero
    exit is an error, never an empty-success report."""

    def __init__(self, name: str, argv: List[str], cwd: Optional[str] = None,
                 timeout: float = 600.0,
                 json_keys: Optional[Iterable[str]] = None,
                 filter: Optional[Callable[[List[Dict[str, Any]], Dict[str, Any]], Iterable[Dict[str, Any]]]] = None,
                 normalize: Optional[Callable[[List[Dict[str, Any]], Dict[str, Any]], Iterable[Dict[str, Any]]]] = None,
                 store: Optional[Callable[[List[Dict[str, Any]], Dict[str, Any]], int]] = None):
        self.name = name
        self.argv = [str(a) for a in argv]
        self.cwd = cwd
        self.timeout = timeout
        self.json_keys = tuple(json_keys or ())
        self._filter = filter
        self._normalize = normalize
        self._store = store

    def fetch(self, params):
        proc = subprocess.run(self.argv, cwd=self.cwd, capture_output=True,
                              text=True, timeout=self.timeout, shell=False)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-800:]
            raise RuntimeError(f"collector command failed rc={proc.returncode}: {tail}")
        out = (proc.stdout or "").strip()
        if not out:
            return []
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            # tolerate logs before the JSON payload: use the last JSON-looking line
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            data = None
            for ln in reversed(lines[-5:]):
                try:
                    data = json.loads(ln)
                    break
                except json.JSONDecodeError:
                    continue
            if data is None:
                raise RuntimeError("collector command produced no JSON on stdout")
        if isinstance(data, dict):
            for k in self.json_keys:
                if isinstance(data.get(k), list):
                    return list(data[k])
            return [data]
        return list(data) if isinstance(data, list) else []

    def filter(self, items, params):
        return list(self._filter(items, params) or []) if self._filter else list(items)

    def normalize(self, items, params):
        return list(self._normalize(items, params) or []) if self._normalize else super().normalize(items, params)

    def store(self, items, params):
        return int(self._store(items, params) or 0) if self._store else super().store(items, params)
