import json
import threading
import urllib.request

import pytest

from multi_agent.data_app import (
    CollectorResult, CommandCollector, DataAppServer, DomainSpec, EntrySpec,
    FunctionCollector, LLMCostLedger, RunStore, domain_dict, get_domain,
    list_domains, register_domain,
)
from multi_agent.data_app.domain import _REGISTRY


@pytest.fixture(autouse=True)
def _clean_registry():
    before = dict(_REGISTRY)
    yield
    _REGISTRY.clear()
    _REGISTRY.update(before)


def test_domain_registry_and_dict():
    spec = DomainSpec(name="demo", title="Demo",
                      entries=(EntrySpec("x", "X", "query", ("a",)),),
                      daily_budget=1.5)
    register_domain(spec)
    assert get_domain("demo") is spec
    d = domain_dict(spec)
    assert d["entries"][0]["id"] == "x" and d["daily_budget"] == 1.5
    with pytest.raises(ValueError):
        register_domain(spec)
    with pytest.raises(KeyError):
        get_domain("nope")


def test_collector_pipeline_and_error():
    stored = []

    def fetch(p):
        return [{"id": 1, "keep": True, "t": 5}, {"id": 2, "keep": False, "t": 7}]

    def flt(items, p):
        return [i for i in items if i["keep"]]

    def st(items, p):
        stored.extend(items)
        return len(items)

    col = FunctionCollector("demo", fetch, filter=flt, store=st)
    res = col.run({})
    assert res.ok and res.fetched == 2 and res.kept == 1 and res.stored == 1
    assert res.items[0]["id"] == 1 and len(stored) == 1

    def boom(p):
        raise RuntimeError("boom")

    bad = FunctionCollector("bad", boom)
    r = bad.run({})
    assert not r.ok and "boom" in r.error


def test_command_collector(tmp_path):
    import sys
    script = tmp_path / "emit.py"
    script.write_text(
        "import json;print(json.dumps({'items':[{'id':'a','v':1},{'id':'b','v':2}]}))",
        encoding="utf-8")
    col = CommandCollector("cmd", [sys.executable, str(script)], json_keys=("items",))
    res = col.run({})
    assert res.ok and res.fetched == 2 and res.stored == 2


def test_cost_ledger_daily_and_budget(tmp_path):
    led = LLMCostLedger(str(tmp_path / "c.db"))
    try:
        led.record("med", role="verifier", model="deepseek-chat",
                   tokens_in=1_000_000, tokens_out=0, fx=7.0, day="2026-12-18")
        led.record("med", role="judge", model="deepseek-chat",
                   tokens_in=0, tokens_out=1_000_000, fx=7.0, day="2026-12-18")
        led.record("stock", role="news", model="deepseek-chat",
                   tokens_in=1_000_000, tokens_out=0, fx=7.0, day="2026-12-18")
        s = led.daily_summary("med", "2026-12-18")
        assert s["calls"] == 2
        assert abs(s["amount_usd"] - (0.27 + 1.10)) < 1e-9
        assert abs(s["amount_cny"] - (0.27 + 1.10) * 7.0) < 1e-6
        assert s["by_role"]["verifier"]["calls"] == 1
        b = led.budget_status("med", "2026-12-18", 5.0)
        assert b["ok"] is False and b["over_by"] > 0
        assert led.allow_ai("med", "2026-12-18", 5.0) is False
        assert led.allow_ai("med", "2026-12-18", 0) is True
    finally:
        led.close()


def test_run_store(tmp_path):
    rs = RunStore(str(tmp_path / "r.db"))
    try:
        rid = rs.create("med", "target", {"target": "URAT1"})
        rs.update(rid, status="running", started_at="2026-12-18T00:00:00+00:00")
        rs.update(rid, status="done", finished_at="2026-12-18T00:00:01+00:00",
                  result_json='{"ok":true}')
        rec = rs.get(rid)
        assert rec["status"] == "done" and rec["params"]["target"] == "URAT1"
        assert rec["result"] == {"ok": True}
        assert rs.counts("med") == {"done": 1}
        with pytest.raises(KeyError):
            rs.update(rid, bogus=1)
    finally:
        rs.close()


def test_server_run_and_daily_report(tmp_path):
    def collector(params):
        return CollectorResult(domain="demo", fetched=2, kept=2, stored=2,
                               items=[{"id": 1}, {"id": 2}])

    register_domain(DomainSpec(name="demo", title="Demo",
                               entries=(EntrySpec("x", "X"),),
                               collector=collector, daily_budget=1.0))
    srv = DataAppServer(str(tmp_path / "s.db"))
    try:
        rid = srv.run_now("demo", "x", {})
        rec = srv.runs.get(rid)
        assert rec["status"] == "done" and rec["result"]["stored"] == 2
        srv.ledger.record("demo", run_id=rid, role="verifier", model="deepseek-chat",
                          tokens_in=100_000, tokens_out=100_000, fx=7.0)
        md, meta = srv.daily_report("demo")
        assert "当天 AI 花费" in md and "¥" in md and "超预算" not in md
        assert meta["cost"]["calls"] == 1 and meta["cost"]["amount_cny"] > 0
        assert "Demo" in md
        assert srv.health("demo")["budget"]["budget_cny"] == 1.0
    finally:
        srv.close()


def test_http_api(tmp_path):
    def collector(params):
        return CollectorResult(domain="webtest",
                               items=[{"id": "x", "n": params.get("n") or 0}])

    register_domain(DomainSpec(name="webtest", title="Web Test", collector=collector))
    srv = DataAppServer(str(tmp_path / "w.db"), host="127.0.0.1", port=0)
    http = srv.make_http()
    port = http.server_address[1]
    th = threading.Thread(target=http.serve_forever, daemon=True)
    th.start()
    try:
        def get(path):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                return json.loads(r.read().decode())

        assert get("/healthz")["ok"] is True
        doms = get("/api/domains")["domains"]
        assert any(d["name"] == "webtest" for d in doms)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/domains/webtest/run",
            data=json.dumps({"entry": "x", "params": {"n": 3}, "wait": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            rec = json.loads(r.read().decode())
        assert rec["status"] == "done"
        assert rec["result"]["items"][0]["n"] == 3
        assert "当天 AI 花费" in get("/api/domains/webtest/daily")["markdown"]
    finally:
        http.shutdown()
        http.server_close()
        srv.close()
