# -*- coding: utf-8 -*-
"""#166 P1：--sessions 传 str 不崩；DSH provider 参与计价键。"""
import datetime as dt
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

for pkg, rel in [("multi_agent", "multi_agent"),
                 ("multi_agent.observability", "multi_agent/observability")]:
    m = sys.modules.get(pkg) or types.ModuleType(pkg)
    m.__path__ = [os.path.join(ROOT, rel)]
    sys.modules[pkg] = m

from multi_agent.observability import dsh_usage as du  # noqa: E402
from multi_agent.observability import cost  # noqa: E402


def test_sessions_str_is_coerced(tmp_path):
    res = du.collect_sessions(dt.datetime.now(), dt.datetime.now(),
                              sessions=str(tmp_path / "missing"))
    assert "error" in res            # 不再是 'str' object has no attribute 'exists'


def test_provider_key_used_when_priced(monkeypatch):
    monkeypatch.setattr(cost, "price_table", lambda: {
        "deepseek:foo": {"input": 1.0, "cached_input": 0.5, "output": 2.0}})
    out = du.summarize_rows([{"provider": "deepseek-official", "model": "foo",
                              "calls": 1, "prompt": 1000, "cached": 0,
                              "completion": 1000}])
    assert out["rows"][0]["model"] == "deepseek:foo"
