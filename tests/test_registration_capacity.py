"""Agent 注册 / 模型 / 并发槽位 / 角色自我上报。

核心口径：
- 一个 AgentRuntime 实例注册一次，可带 model/model_kind/models/slots/meta；
- 角色可自报 want_to_do/can_do，但自报**不授予派活动作**，动作仍以 handler 为准；
- Hub 按注册槽位报 in_use/available_slots，派活优先空闲、其次负载最低、平局轮转。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from multi_agent import protocol
from multi_agent.client import AgentRuntime
from multi_agent.hub import Hub
from multi_agent.registry import Registry, RegistryPersistError
from multi_agent.store import TaskStore


def test_protocol_accepts_registration_metadata_and_self_reports():
    msg = protocol.validate(protocol.envelope(
        "register", agent_id="a1",
        roles=[{"name": "macro", "actions": ["brief"],
                "want_to_do": ["写日报", {"text": "盯盘"}],
                "can_do": [{"description": "拆因子"}]}],
        model="deepseek-v4", model_kind="think",
        models=["deepseek-v4", "claude-sonnet"],
        capacity=3, meta={"provider": "test"}))
    assert msg["slots"] == 3
    role = msg["roles"][0]
    assert role["want_to_do"] == ["写日报", "盯盘"]
    assert role["can_do"] == ["拆因子"]
    assert role["actions"] == ["brief"]  # 自报不扩权


@pytest.mark.parametrize("bad", [
    {"slots": 0}, {"slots": True}, {"slots": "2"},
    {"models": "m1"}, {"models": [""]}, {"meta": []},
    {"roles": [{"name": "r", "actions": ["x"], "can_do": "not-a-list"}]},
])
def test_protocol_rejects_bad_registration_fields(bad):
    kwargs = {"agent_id": "a1",
              "roles": [{"name": "r", "actions": ["x"]}]}
    kwargs.update(bad)
    with pytest.raises(protocol.ProtocolError):
        protocol.validate(protocol.envelope("register", **kwargs))


def test_runtime_slots_default_to_concurrency_and_manifest_keeps_reports():
    rt = AgentRuntime("http://hub.invalid", "a1", [{
        "name": "r1", "actions": ["argue", "ghost"],
        "want_to_do": ["想调研"], "can_do": ["能写报告"],
    }], concurrency=3, model="m1", model_kind="think",
        models=["m1", "m2"], meta={"tier": "fast"})
    assert rt.slots == 3
    rt.add_handler("r1", "argue", lambda p, c: {"ok": True})
    manifest = rt.manifest()
    # 只登记真的有 handler 的动作；没 handler 的 ghost 不能派
    assert manifest == [{"name": "r1", "actions": ["argue"],
                         "description": "", "want_to_do": ["想调研"],
                         "can_do": ["能写报告"]}]
    captured = {}

    def fake_register(agent_id, roles, **kwargs):
        captured.update({"agent_id": agent_id, "roles": roles, **kwargs})
        return {"ok": True}

    rt.client.register = fake_register  # type: ignore[assignment]
    rt._register_with_retry(manifest)
    assert captured["model"] == "m1"
    assert captured["model_kind"] == "think"
    assert captured["models"] == ["m1", "m2"]
    assert captured["slots"] == 3
    assert captured["meta"] == {"tier": "fast"}

    explicit = AgentRuntime("http://hub.invalid", "a2",
                            [{"name": "r1", "actions": ["argue"]}],
                            concurrency=8, slots=2)
    assert explicit.slots == 2  # 多 worker 共享同一模型配额时按真实配额报


def test_self_report_does_not_grant_dispatchable_actions():
    hub = Hub(db_path=":memory:")
    try:
        hub.registry.register(protocol.validate(protocol.envelope(
            "register", agent_id="a1",
            roles=[{"name": "r1", "actions": ["argue"],
                    "can_do": ["delete_everything"]}])))
        assert hub.registry.find("r1", "argue")
        assert hub.registry.find("r1", "delete_everything") == []
    finally:
        hub.store.close()


def test_registry_roundtrips_model_capacity_and_reports(tmp_path):
    path = tmp_path / "registry.json"
    reg = Registry(persist_path=str(path))
    reg.register({
        "agent_id": "a1",
        "roles": [{"name": "r1", "actions": ["argue"],
                   "want_to_do": ["写日报"], "can_do": ["画图"]}],
        "model": "m1", "model_kind": "judge", "models": ["m1", "m2"],
        "slots": 4, "meta": {"host": "x"},
    })
    loaded = Registry(persist_path=str(path))
    rec = loaded.get("a1")
    assert rec is not None
    assert rec.model == "m1" and rec.model_kind == "judge"
    assert rec.models == ["m1", "m2"] and rec.slots == 4
    assert rec.meta == {"host": "x"}
    assert rec.roles[0]["want_to_do"] == ["写日报"]
    assert rec.roles[0]["can_do"] == ["画图"]


def test_registry_rolls_back_when_persist_fails(tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    reg = Registry(persist_path=str(path))
    reg.register({"agent_id": "a1", "roles": [{"name": "r1", "actions": ["x"]}]})

    def boom(self):
        raise RegistryPersistError("disk full")

    monkeypatch.setattr(reg, "_save_locked", boom.__get__(reg, Registry))
    with pytest.raises(RegistryPersistError):
        reg.register({"agent_id": "a2", "roles": [{"name": "r1", "actions": ["x"]}]})
    assert reg.get("a2") is None

    with pytest.raises(RegistryPersistError):
        reg.register({"agent_id": "a1", "roles": [{"name": "r1", "actions": ["y"]}]})
    assert reg.get("a1").roles[0]["actions"] == ["x"]  # 旧值回滚

    with pytest.raises(RegistryPersistError):
        reg.heartbeat("a1")
    with pytest.raises(RegistryPersistError):
        reg.deregister("a1")
    assert reg.get("a1") is not None


def test_registry_real_save_error_sets_last_error(tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    reg = Registry(persist_path=str(path))
    reg.register({"agent_id": "a1", "roles": [{"name": "r1", "actions": ["x"]}]})

    def no_write(self, *a, **k):
        raise OSError("read-only fs")

    monkeypatch.setattr(Path, "write_text", no_write)
    with pytest.raises(RegistryPersistError):
        reg.register({"agent_id": "a2", "roles": [{"name": "r1", "actions": ["x"]}]})
    assert reg.get("a2") is None
    assert reg.last_persist_error and "read-only fs" in reg.last_persist_error


def test_hub_agent_dicts_exposes_slots_and_reports():
    hub = Hub(db_path=":memory:")
    try:
        hub.registry.register({
            "agent_id": "a1", "model": "m1", "model_kind": "think",
            "models": ["m1", "m2"], "slots": 3,
            "roles": [{"name": "r1", "actions": ["go"],
                       "want_to_do": ["想干"], "can_do": ["能干"]}],
        })
        hub.registry.register({
            "agent_id": "a2", "roles": [{"name": "r1", "actions": ["go"]}],
            "slots": 1,
        })
        # 占住 a1 一个槽位
        t, _ = hub.store.create(capability="r1", action="go", params={})
        hub.store.update(t["id"], state="assigned", agent_id="a1")
        rows = {a["agent_id"]: a for a in hub.agent_dicts()}
        assert rows["a1"]["slots"] == 3
        assert rows["a1"]["in_use"] == 1
        assert rows["a1"]["available_slots"] == 2
        assert rows["a1"]["models"] == ["m1", "m2"]
        assert rows["a1"]["roles"][0]["can_do"] == ["能干"]
        assert rows["a2"]["slots"] == 1 and rows["a2"]["available_slots"] == 1
        stats = hub.stats()
        assert stats["slots_total"] == 4
        assert stats["slots_available"] == 3
    finally:
        hub.store.close()


def _sig_task(capability="r1", action="go"):
    return {"capability": capability, "action": action, "labels": {}}


def _occupy(store: TaskStore, agent_id: str, n: int):
    for _ in range(n):
        t, _ = store.create(capability="other", action="x", params={})
        store.update(t["id"], state="assigned", agent_id=agent_id)


def test_pick_agent_prefers_lowest_load_ratio_then_rotates():
    hub = Hub(db_path=":memory:")
    try:
        hub.registry.register({"agent_id": "a1", "slots": 1,
                               "roles": [{"name": "r1", "actions": ["go"]}]})
        hub.registry.register({"agent_id": "a2", "slots": 2,
                               "roles": [{"name": "r1", "actions": ["go"]}]})
        hub.registry.register({"agent_id": "a3", "slots": 3,
                               "roles": [{"name": "r1", "actions": ["go"]}]})
        # 无负载：三人都有空槽，按轮转尽量铺开
        picks = {hub._pick_agent(_sig_task(), set()).agent_id for _ in range(6)}
        assert len(picks) >= 2
        # a1 满、a2 占 1/2、a3 占 0 → 选负载比例最低的 a3
        _occupy(hub.store, "a1", 1)
        _occupy(hub.store, "a2", 1)
        assert hub._pick_agent(_sig_task(), set()).agent_id == "a3"
        # a3 占 1/3 仍比 a2 的 1/2 低
        _occupy(hub.store, "a3", 1)
        assert hub._pick_agent(_sig_task(), set()).agent_id == "a3"
        # a3 占 2/3 > a2 的 1/2 → 选 a2
        _occupy(hub.store, "a3", 1)
        assert hub._pick_agent(_sig_task(), set()).agent_id == "a2"
    finally:
        hub.store.close()


def test_pick_agent_respects_slots_without_dropping_tasks():
    hub = Hub(db_path=":memory:")
    try:
        hub.registry.register({"agent_id": "a1", "slots": 1,
                               "labels": {"agent_id": "a1"},
                               "roles": [{"name": "r1", "actions": ["go"]}]})
        hub.registry.register({"agent_id": "a2", "slots": 1,
                               "labels": {"agent_id": "a2"},
                               "roles": [{"name": "r1", "actions": ["go"]}]})
        _occupy(hub.store, "a1", 1)
        # a1 满了，仍然派给有空槽的 a2
        for _ in range(4):
            assert hub._pick_agent(_sig_task(), set()).agent_id == "a2"
        # 两个都满时仍返回候选（Hub 不丢任务，只做优先级）
        _occupy(hub.store, "a2", 1)
        assert hub._pick_agent(_sig_task(), set()) is not None
        # labels 定向 a1 仍然选中 a1（哪怕满了）
        task = {"capability": "r1", "action": "go", "labels": {"agent_id": "a1"}}
        assert hub._pick_agent(task, set()).agent_id == "a1"
    finally:
        hub.store.close()
