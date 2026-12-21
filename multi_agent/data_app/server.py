"""Data-app server: one collector per domain, two hosts (standalone / plugin).

Standalone mode: `python -m multi_agent.data_app serve` (or run a single job
from the CLI). Plugin mode: a DSH sidebar Host API calls these same HTTP
endpoints; the page only reads/triggers jobs, the collector runs in the
background worker. Run state + LLM cost live in the shared sqlite db."""
from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from .domain import domain_dict, get_domain, list_domains
from .ledger import LLMCostLedger
from .runs import RunStore

__all__ = ["DataAppServer", "make_handler"]


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class DataAppServer:
    def __init__(self, db_path: str, host: str = "127.0.0.1",
                 port: int = 8768, fx: float = 7.2):
        self.db_path = db_path
        self.host = host
        self.port = int(port)
        self.fx = float(fx)
        self.runs = RunStore(db_path)
        self.ledger = LLMCostLedger(db_path)
        self._http = None

    # ── jobs ──────────────────────────────────────────────────────────
    def submit(self, domain: str, entry: Optional[str] = None,
               params: Optional[Dict[str, Any]] = None) -> str:
        spec = get_domain(domain)
        run_id = self.runs.create(domain, entry, params or {})
        t = threading.Thread(target=self._run, args=(run_id, spec, dict(params or {})),
                             daemon=True)
        t.start()
        return run_id

    def run_now(self, domain: str, entry: Optional[str] = None,
                params: Optional[Dict[str, Any]] = None) -> str:
        spec = get_domain(domain)
        run_id = self.runs.create(domain, entry, params or {})
        self._run(run_id, spec, dict(params or {}))
        return run_id

    def _run(self, run_id: str, spec, params: Dict[str, Any]) -> None:
        self.runs.update(run_id, status="running", started_at=_now())
        try:
            if spec.collector is None:
                raise RuntimeError(f"domain {spec.name!r} has no collector")
            result = spec.collector(params)
            if hasattr(result, "as_dict"):
                data = result.as_dict()
            elif isinstance(result, dict):
                data = result
            else:
                data = {"items": list(result or [])}
            blob = json.dumps(data, ensure_ascii=False, default=str)
            if isinstance(data, dict) and data.get("error"):
                self.runs.update(run_id, status="failed", finished_at=_now(),
                                 result_json=blob, error=str(data["error"]))
            else:
                self.runs.update(run_id, status="done", finished_at=_now(),
                                 result_json=blob)
        except Exception as exc:
            self.runs.update(run_id, status="failed", finished_at=_now(),
                             error=f"{type(exc).__name__}: {exc}")

    # ── read views ────────────────────────────────────────────────────
    def health(self, domain: Optional[str] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "now": _now(),
            "domains": [domain_dict(d) for d in list_domains()],
            "runs": self.runs.counts(domain),
            "cost_today": self.ledger.daily_summary(domain),
        }
        if domain:
            spec = get_domain(domain)
            out["domain"] = domain
            out["budget"] = self.ledger.budget_status(domain, None, spec.daily_budget)
            out["recent_runs"] = self.runs.list(domain, 10)
        return out

    def daily_report(self, domain: str, day: Optional[str] = None):
        spec = get_domain(domain)
        s = self.ledger.daily_summary(domain, day)
        b = self.ledger.budget_status(domain, day, spec.daily_budget)
        runs = [r for r in self.runs.list(domain, 500)
                if (r.get("created_at") or "")[:10] == s["day"]]
        status_counts: Dict[str, int] = {}
        for r in runs:
            status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
        lines = [f"# {spec.title} · 今日 AI 花费（{s['day']}）", ""]
        lines.append(
            "- **当天 AI 花费：¥%.4f**（USD %.6f），调用 %d 次，输入 %d tok，输出 %d tok"
            % (s["amount_cny"], s["amount_usd"], s["calls"], s["tokens_in"], s["tokens_out"]))
        if b["budget_cny"] > 0:
            verdict = "正常" if b["ok"] else ("超预算 ¥%.4f —— 建议关闭该域 AI 阶段" % b["over_by"])
            lines.append(f"- 日预算：¥{b['budget_cny']:.2f}，状态：{verdict}")
        else:
            lines.append("- 日预算：未设置（DomainSpec.daily_budget 可设上限）")
        if s["by_role"]:
            lines.append("- 按角色：")
            for role, v in sorted(s["by_role"].items(), key=lambda kv: -kv[1]["amount_cny"]):
                lines.append("  - %s：¥%.4f / %d 次 / in %d tok / out %d tok"
                             % (role, v["amount_cny"], v["calls"], v["tokens_in"], v["tokens_out"]))
        else:
            lines.append("- 按角色：（今日暂无 LLM 调用）")
        lines.append("- 当日运行：%d 个（%s）" % (len(runs),
                     ", ".join(f"{k}={v}" for k, v in sorted(status_counts.items())) or "无"))
        lines.append("")
        lines.append("> 采集器本身不花 AI 费用；只有评审/验证/裁决/估值等 AI 阶段计费。")
        return "\n".join(lines), {"cost": s, "budget": b, "runs": len(runs)}

    # ── HTTP (plugin Host API / standalone) ──────────────────────────
    def make_http(self):
        return ThreadingHTTPServer((self.host, self.port), make_handler(self))

    def serve(self, block: bool = True):
        http = self.make_http()
        self._http = http
        if block:
            try:
                http.serve_forever()
            finally:
                http.server_close()
        return http

    def close(self) -> None:
        if self._http is not None:
            try:
                self._http.shutdown()
                self._http.server_close()
            except (OSError, RuntimeError):
                pass
            self._http = None
        self.runs.close()
        self.ledger.close()


def _json(handler: BaseHTTPRequestHandler, code: int, payload: Any) -> None:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class _Handler(BaseHTTPRequestHandler):
    server_version = "dsh-data-app/1"
    broker: DataAppServer = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # keep output quiet for the plugin host
        return

    def _parts(self):
        u = urllib.parse.urlparse(self.path)
        return [p for p in u.path.split("/") if p], urllib.parse.parse_qs(u.query)

    def do_GET(self):
        parts, qs = self._parts()
        try:
            if not parts or parts == ["healthz"]:
                _json(self, 200, {"ok": True, "service": "data_app", "now": _now()})
                return
            if parts == ["api", "domains"]:
                _json(self, 200, {"domains": [domain_dict(d) for d in list_domains()]})
                return
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "domains":
                domain = parts[2]
                if len(parts) == 3:
                    _json(self, 200, domain_dict(get_domain(domain)))
                    return
                tail = parts[3]
                if tail == "health":
                    _json(self, 200, self.broker.health(domain))
                    return
                if tail == "runs":
                    _json(self, 200, {"runs": self.broker.runs.list(domain, int(qs.get("limit", ["30"])[0]))})
                    return
                if tail == "cost":
                    day = qs.get("day", [None])[0]
                    _json(self, 200, self.broker.ledger.daily_summary(domain, day))
                    return
                if tail == "daily":
                    day = qs.get("day", [None])[0]
                    md, meta = self.broker.daily_report(domain, day)
                    _json(self, 200, {"markdown": md, **meta})
                    return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "runs":
                rec = self.broker.runs.get(parts[2])
                if rec is None:
                    _json(self, 404, {"error": "run not found"})
                else:
                    _json(self, 200, rec)
                return
            _json(self, 404, {"error": "not found", "path": self.path})
        except KeyError as exc:
            _json(self, 404, {"error": str(exc)})
        except Exception as exc:
            _json(self, 500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self):
        parts, _ = self._parts()
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
        except Exception as exc:
            _json(self, 400, {"error": f"bad JSON: {exc}"})
            return
        try:
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "domains" and parts[3] == "run":
                domain = parts[2]
                entry = body.get("entry")
                params = body.get("params") or {}
                if body.get("wait"):
                    rid = self.broker.run_now(domain, entry, params)
                    _json(self, 200, self.broker.runs.get(rid))
                else:
                    rid = self.broker.submit(domain, entry, params)
                    _json(self, 202, {"run_id": rid, "status": "queued"})
                return
            _json(self, 404, {"error": "not found", "path": self.path})
        except KeyError as exc:
            _json(self, 404, {"error": str(exc)})
        except Exception as exc:
            _json(self, 500, {"error": f"{type(exc).__name__}: {exc}"})


def make_handler(broker: DataAppServer):
    return type("BoundHandler", (_Handler,), {"broker": broker})
