"""NAT 打洞判定：STUN 画像 + 两个端点能不能打洞。"""
from __future__ import annotations

from multi_agent.integrations import punch_check as pc


def _endpoint(mapped, symmetric_hint=None, nat_type=None):
    return {"mapped": list(mapped), "symmetric_hint": symmetric_hint,
            "nat_type": nat_type or "unknown"}


def test_assess_both_cone_passes():
    out = pc.assess({"a": _endpoint(("1.2.3.4", 50000), False, "cone"),
                     "b": _endpoint(("5.6.7.8", 50001), False, "cone")})
    assert out["verdict"] == "pass" and out["can_punch"] is True
    assert out["relay_recommended"] is False


def test_assess_both_symmetric_fails_and_recommends_relay():
    out = pc.assess({"a": _endpoint(("1.2.3.4", 50000), True, "symmetric"),
                     "b": _endpoint(("5.6.7.8", 50001), True, "symmetric")})
    assert out["verdict"] == "fail" and out["can_punch"] is False
    assert out["relay_recommended"] is True


def test_assess_one_symmetric_is_suspect_not_pass():
    out = pc.assess({"a": _endpoint(("1.2.3.4", 50000), True, "symmetric"),
                     "b": _endpoint(("5.6.7.8", 50001), False, "cone")})
    assert out["verdict"] == "suspect" and out["can_punch"] is None
    assert out["relay_recommended"] is True


def test_assess_ticket_only_is_unknown_not_pass():
    out = pc.assess({"a": "A1|1.2.3.4|50659|8792|agent-a",
                     "b": "A1|5.6.7.8|44123|8792|agent-b"})
    assert out["verdict"] == "suspect" and out["can_punch"] is None


def test_assess_missing_mapping_is_unknown():
    out = pc.assess({"a": {"mapped": None, "symmetric_hint": False},
                     "b": _endpoint(("5.6.7.8", 50001), False, "cone")})
    assert out["verdict"] == "unknown" and out["can_punch"] is None


def test_probe_uses_all_servers_and_detects_symmetric(monkeypatch):
    calls = []

    def fake_stun(sock, server, timeout=3.0):
        calls.append(server)
        return ("1.2.3.4", 50000 + len(calls))

    monkeypatch.setattr(pc, "stun_bind", fake_stun)
    out = pc.probe({"id": "a", "port": 0, "timeout": 0.1,
                    "servers": [["127.0.0.1", 1], ["127.0.0.1", 2]]})
    assert out["ok"] is True and out["symmetric_hint"] is True
    assert out["nat_type"] == "symmetric" and out["verdict"] == "suspect"
    assert len(calls) == 2
    assert out["ticket"].startswith("A1|1.2.3.4|")


def test_probe_stable_mapping_is_cone(monkeypatch):
    monkeypatch.setattr(pc, "stun_bind",
                        lambda sock, server, timeout=3.0: ("1.2.3.4", 50000))
    out = pc.probe({"id": "a", "port": 0, "timeout": 0.1,
                    "servers": [["127.0.0.1", 1], ["127.0.0.1", 2]]})
    assert out["ok"] is True and out["symmetric_hint"] is False
    assert out["nat_type"] == "cone" and out["verdict"] == "pass"
    assert out["can_punch"] is True


def test_probe_no_stun_is_not_ok(monkeypatch):
    monkeypatch.setattr(pc, "stun_bind",
                        lambda sock, server, timeout=3.0: None)
    out = pc.probe({"id": "a", "port": 0, "timeout": 0.1,
                    "servers": [["127.0.0.1", 1]]})
    assert out["ok"] is False and out["verdict"] == "unknown"
    assert out["mapped"] is None and out["ticket"] is None
