"""DSH 适配：一个 Agent 一个角色——每个 Agent 只看得见自己角色的 tool。"""
from __future__ import annotations

import pytest

from multi_agent.mcp import MCPServer

ROLES = [{"roles": [{"name": "bull_policy", "actions": ["argue"]},
                    {"name": "bear_valuation", "actions": ["argue"]},
                    {"name": "supervisor", "actions": ["argue", "verdict"]}]}]


def _srv(monkeypatch, only=None):
    srv = MCPServer(hub_url="http://127.0.0.1:8787", only_capabilities=only)
    monkeypatch.setattr(srv, "_agents", lambda: ROLES)
    return srv


def test_role_server_only_lists_its_own_tools(monkeypatch):
    srv = _srv(monkeypatch, only=["bull_policy"])
    assert [t["name"] for t in srv.tools()] == ["bull_policy__argue"]
    assert srv._resolve("bear_valuation__argue") is None


def test_role_server_cannot_call_other_roles(monkeypatch):
    """看得见的才调得动：别的角色 tool 名直接判未知，防止越权替别人发言。"""
    srv = _srv(monkeypatch, only=["bull_policy"])
    resp = srv._call(1, {"name": "bear_valuation__argue", "arguments": {}})
    assert "error" in resp


def test_no_role_means_full_hub(monkeypatch):
    srv = _srv(monkeypatch, only=None)
    names = {t["name"] for t in srv.tools()}
    assert {"bull_policy__argue", "bear_valuation__argue", "supervisor__verdict"} <= names


def test_multiple_roles_allowed(monkeypatch):
    srv = _srv(monkeypatch, only=["bull_policy", "supervisor"])
    names = {t["name"] for t in srv.tools()}
    assert names == {"bull_policy__argue", "supervisor__argue", "supervisor__verdict"}
