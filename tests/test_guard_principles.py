"""guard 判词表：判词 -> 原则的对应，未知判词不猜。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent import guard  # noqa: E402


def test_explain_maps_verdict_to_principle():
    assert guard.explain("forged")["principle"] == "explain-the-number"
    assert guard.explain("incomplete")["principle"] == "prove-it-works"
    assert guard.explain("not-a-verdict") == {}


def test_evaluate_carries_principle():
    v = guard.evaluate({"records": []}, {"min": 1})
    assert v["verdict"] == "missing"
    assert v["principle"]["principle"] == "prove-it-works"

    ok = guard.evaluate({"records": [{"id": 1}]}, {"min": 1})
    assert ok["verdict"] == "pass"
    assert ok["principle"]["principle"] == "encode-lessons-in-structure"