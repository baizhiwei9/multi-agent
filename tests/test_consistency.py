"""多路一致性判定：单路只算弱证据，异向要标冲突。"""
from __future__ import annotations

from multi_agent.frameworks.consistency import agree


def test_single_route_is_weak():
    r = agree([{"route": "s36", "verdict": "supported"}])
    assert r["verdict"] == "inconclusive"
    assert r["weak"] is True
    assert r["n_supported"] == 1


def test_two_routes_supported():
    r = agree([{"route": "s36", "verdict": "supported"},
               {"route": "s37", "verdict": "supported"}])
    assert r["verdict"] == "supported"
    assert r["weak"] is False
    assert set(r["by_route"]) == {"s36", "s37"}


def test_two_routes_refuted():
    r = agree([{"route": "a", "verdict": "refuted"},
               {"route": "b", "verdict": "refuted"}])
    assert r["verdict"] == "refuted"


def test_conflict_not_majority():
    """一支持一否 → conflict；不按多数票收口。"""
    r = agree([{"route": "a", "verdict": "supported"},
               {"route": "b", "verdict": "refuted"}])
    assert r["verdict"] == "conflict"
    assert r["conflict_routes"]["supported"] == ["a"]
    assert r["conflict_routes"]["refuted"] == ["b"]


def test_need_three_requires_three():
    r = agree([{"route": "a", "verdict": "supported"},
               {"route": "b", "verdict": "supported"}], need=3)
    assert r["verdict"] == "inconclusive"
    assert r["weak"] is True


def test_empty_and_inconclusive_reports():
    r = agree([])
    assert r["verdict"] == "inconclusive"
    assert r["n_routes"] == 0
    r2 = agree([{"route": "a", "verdict": "inconclusive"},
                {"route": "b", "verdict": "supported"}])
    assert r2["verdict"] == "inconclusive"


def test_unknown_verdict_normalized():
    r = agree([{"route": "a", "verdict": "maybe"},
               {"route": "b", "verdict": "maybe"}])
    assert r["verdict"] == "inconclusive"
    assert set(r["by_route"].values()) == {"inconclusive"}