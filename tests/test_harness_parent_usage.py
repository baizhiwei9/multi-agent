# -*- coding: utf-8 -*-
"""#170 P1：费用必须认 result["_hub_usage"]（仓库既有约定），否则 closeout 恒为 0。"""
import importlib.util
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

for pkg, rel in [("multi_agent", "multi_agent"), ("multi_agent.harness", "multi_agent/harness")]:
    m = sys.modules.get(pkg) or types.ModuleType(pkg)
    m.__path__ = [os.path.join(ROOT, rel)]
    sys.modules[pkg] = m

spec = importlib.util.spec_from_file_location(
    "multi_agent.harness.runtime", os.path.join(ROOT, "multi_agent/harness/runtime.py"))
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def test_usage_reads_hub_usage():
    tokens, cost = runtime._usage({"_hub_usage": {
        "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "cost": 0.02}})
    assert (tokens, cost) == (15, 0.02)


def test_usage_keeps_legacy_shape():
    assert runtime._usage({"usage": {"total_tokens": 7}, "cost": 0.01}) == (7, 0.01)
