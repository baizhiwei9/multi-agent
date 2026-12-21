"""CLI / standalone mode: serve, run, health, daily, cost, domains."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, List, Optional

from .adapters import register_builtin
from .domain import domain_dict, list_domains
from .server import DataAppServer
from .cost_report import render_cost_report
from .domain import get_domain

DEFAULT_DB = (os.environ.get("DATA_APP_DB")
              or os.path.join(os.getcwd(), "out", "data_app", "data_app.db"))
DEFAULT_PORT = int(os.environ.get("DATA_APP_PORT", "8768"))


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))


def main(argv: Optional[List[str]] = None) -> int:
    register_builtin()
    p = argparse.ArgumentParser(
        prog="python -m multi_agent.data_app",
        description="Data-app framework: deterministic collectors + shared DB + "
                    "standalone/plugin server + AI cost ledger.")
    p.add_argument("--db", default=DEFAULT_DB, help="shared sqlite db (runs + LLM costs)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="standalone mode: HTTP API + background jobs")
    s.add_argument("--host", default=os.environ.get("DATA_APP_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub.add_parser("domains", help="list registered domains")
    r = sub.add_parser("run", help="run one domain collector")
    r.add_argument("domain")
    r.add_argument("--entry")
    r.add_argument("--params", default="{}")
    r.add_argument("--wait", action="store_true", help="run in foreground and print the record")
    h = sub.add_parser("health", help="show runs + today's AI cost")
    h.add_argument("domain", nargs="?")
    d = sub.add_parser("daily", help="print the markdown daily report including today's AI cost")
    d.add_argument("domain")
    d.add_argument("--day")
    c = sub.add_parser("cost", help="show today's LLM cost ledger summary")
    c.add_argument("domain", nargs="?")
    c.add_argument("--day")
    cr = sub.add_parser("cost-report", help="cost-only daily report (no news summary)")
    cr.add_argument("domain", nargs="?")
    cr.add_argument("--day")
    a = p.parse_args(argv)

    if a.cmd == "domains":
        _print([domain_dict(x) for x in list_domains()])
        return 0
    srv = DataAppServer(a.db, host=getattr(a, "host", "127.0.0.1"),
                        port=getattr(a, "port", DEFAULT_PORT))
    try:
        if a.cmd == "serve":
            print(f"data-app server: http://{srv.host}:{srv.port}  "
                  f"(standalone mode; plugin Host API calls the same endpoints)", flush=True)
            srv.serve()
            return 0
        if a.cmd == "run":
            try:
                params = json.loads(a.params)
            except ValueError as exc:
                print(f"bad --params JSON: {exc}", file=sys.stderr)
                return 2
            rid = (srv.run_now(a.domain, a.entry, params) if a.wait
                   else srv.submit(a.domain, a.entry, params))
            _print(srv.runs.get(rid) if a.wait else {"run_id": rid, "status": "queued"})
            return 0
        if a.cmd == "health":
            _print(srv.health(a.domain))
            return 0
        if a.cmd == "daily":
            md, _meta = srv.daily_report(a.domain, a.day)
            print(md)
            return 0
        if a.cmd == "cost":
            _print(srv.ledger.daily_summary(a.domain, a.day))
            return 0
        if a.cmd == "cost-report":
            budget = get_domain(a.domain).daily_budget if a.domain else 0.0
            print(render_cost_report(srv.ledger, a.domain, a.day, budget))
            return 0
        return 0
    finally:
        if a.cmd != "serve":
            srv.close()
