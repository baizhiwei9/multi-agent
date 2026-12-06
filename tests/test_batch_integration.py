"""multi_agent.integrations.batch 的单测：批量入口、描述、分发、挂载。

全部用假采集函数 / 假检索命令，不联网、不写库。
"""
from __future__ import annotations

import pytest

from multi_agent.integrations import batch


class _FakeRuntime:
    def __init__(self) -> None:
        self.handlers = {}

    def add_handler(self, capability, action, fn) -> None:
        self.handlers[(capability, action)] = fn


def test_collect_one_call_with_all_codes(monkeypatch):
    """一次调用带全部 codes（去重），返回 ok 列表与耗时。"""
    seen = {}

    def refresh(codes, concurrency=6, timeout=None, retries=3):
        seen["codes"] = list(codes)
        seen["concurrency"] = concurrency
        return {"ok": {c: 1 for c in codes}, "failed": {}, "skipped": {},
                "elapsed_ms": 1234, "groups": {"cn": {"ok": len(codes)}}}

    monkeypatch.setattr(batch, "_import_refresh", lambda: refresh)
    res = batch.collect(["CN.RRR", "CN.M0", "CN.RRR", ""], concurrency=4)

    assert seen["codes"] == ["CN.RRR", "CN.M0"], "没有一次交整批/没去重"
    assert seen["concurrency"] == 4
    assert res["ok"] == ["CN.RRR", "CN.M0"]
    assert res["elapsed_s"] == 1.234
    assert res["complete"] is True


def test_collect_normalizes_failed(monkeypatch):
    """failed 里的 dict 压成错误文本，ok 只列真正成功的。"""
    def refresh(codes, concurrency=6, timeout=None, retries=3):
        return {"ok": {"A": 1},
                "failed": {"B": {"error": "TimeoutError: 单 key 超时 90s", "attempts": 4}},
                "skipped": {"C": "无数据源"}, "elapsed_ms": 500}

    monkeypatch.setattr(batch, "_import_refresh", lambda: refresh)
    res = batch.collect(["A", "B", "C"])

    assert res["ok"] == ["A"]
    assert res["failed"] == {"B": "TimeoutError: 单 key 超时 90s"}
    assert res["skipped"] == {"C": "无数据源"}


def test_collect_empty_is_noop():
    res = batch.collect([])
    assert res["requested"] == 0 and res["ok"] == [] and res["complete"] is True


def test_dispatch_routes_collect(monkeypatch):
    monkeypatch.setattr(
        batch, "_import_refresh",
        lambda: (lambda codes, concurrency=6, timeout=None, retries=3:
                 {"ok": {c: 1 for c in codes}, "failed": {}}))
    res = batch.dispatch("data.collect", {"codes": ["X", "Y"], "concurrency": 2})
    assert res["ok"] == ["X", "Y"]


def test_dispatch_rejects_scalar_codes():
    res = batch.dispatch("data.collect", {"codes": "CN.RRR"})
    assert res["ok"] is False and "列表" in res["error"]


def test_search_requires_batch_cmd(monkeypatch):
    monkeypatch.delenv(batch.SEARCH_BATCH_ENV, raising=False)
    res = batch.search([{"query": "x"}])
    assert res["ok"] is False and batch.SEARCH_BATCH_ENV in res["error"]


def test_search_batch_passes_whole_list(monkeypatch):
    seen = {}

    def fake_cmd(cmd, queries, timeout=180):
        seen["cmd"] = cmd
        seen["queries"] = list(queries)
        return [{"query": "q1", "url": "http://x", "share_pct": 12.3}]

    monkeypatch.setattr(batch, "_run_search_cmd", fake_cmd)
    res = batch.search([{"query": "q1"}, {"query": "q2"}], cmd="fake-search")

    assert seen["cmd"] == "fake-search"
    assert len(seen["queries"]) == 2, "没有一次交整批"
    assert res["ok"] is True and len(res["hits"]) == 1


def test_register_mounts_two_actions():
    rt = _FakeRuntime()
    batch.register(rt)
    assert set(rt.handlers) == {("data", "collect"), ("search", "batch")}


def test_attach_is_alias_of_register():
    assert batch.attach is batch.register


def test_tool_specs_tell_model_to_batch():
    by_name = {spec["function"]["name"]: spec["function"] for spec in batch.TOOL_SPECS}
    for name in ("data.collect", "search.batch"):
        desc = by_name[name]["description"]
        assert "列表" in desc and "一次" in desc, f"{name} 描述没写清批量"
    assert by_name["data.collect"]["parameters"]["required"] == ["codes"]