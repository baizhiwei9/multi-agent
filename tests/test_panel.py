"""管理面板：profile 校验、三级挂载、模型拦截、认领原子性、HTTP 路由。"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest

from multi_agent.modes import MODES, get_mode, list_modes
from multi_agent.panel.inventory import HubProbe, PanelState
from multi_agent.panel.profile import ProfileError, load_profile
from multi_agent.panel.server import PanelServer

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "config" / "profiles"


# ---------------- 模式抽象 ----------------

def test_three_modes_are_distinct_and_typed():
    assert set(MODES) == {"plugin", "standalone", "panel"}
    assert [m["name"] for m in list_modes()][-1] == "panel"
    assert get_mode("panel").needs_hub is True
    assert get_mode("plugin").needs_hub is False
    assert any("模型未配置" in r for r in MODES["panel"].rules)


def test_unknown_mode_rejected():
    with pytest.raises(SystemExit):
        get_mode("magic")


# ---------------- 三份示例配置 ----------------

@pytest.mark.parametrize("name,agents,roles", [
    ("debate_stock", 5, 10),
    ("balance_ai", 5, 15),
    ("meeting", 4, 6),
])
def test_example_profiles_load(name, agents, roles):
    prof = load_profile(str(PROFILES / f"{name}.yaml"))
    counts = prof.counts()
    assert counts["agents"] == agents
    assert counts["roles"] == roles
    assert counts["models"] >= 3
    assert prof.source.endswith(f"{name}.yaml")


def test_balance_ai_role_keeps_project_actions():
    """角色表要跟 futures_balance.py 对得上：A 能 build_sheet，J 能 final_report。"""
    prof = load_profile(str(PROFILES / "balance_ai.yaml"))
    assert prof.roles["A"].actions == ["build_sheet", "fetch_official", "inventory"]
    assert prof.roles["J"].actions == ["final_report"]
    assert prof.roles["A"].agent == "balance-a"


# ---------------- 校验 ----------------

def _write(tmp_path: Path, text: str) -> str:
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    return str(p)


BASE = """
profile: t
models:
  deep: {kind: think, model: m1}
agents:
  - id: a1
    model: deep
    roles: [r1]
roles:
  - {name: r1, agent: a1, actions: [argue]}
"""


def test_unknown_skill_reference_is_error(tmp_path):
    bad = BASE.replace("actions: [argue]}", "actions: [argue], skills: [nope]}")
    with pytest.raises(ProfileError, match="未登记的技能"):
        load_profile(_write(tmp_path, bad))


def test_role_owner_conflict_is_error(tmp_path):
    bad = BASE + "  - {name: r1, agent: a1, actions: [x]}\n"
    bad = bad.replace("    roles: [r1]", "    roles: [r1]\n  - {id: a2, roles: [r1]}")
    with pytest.raises(ProfileError, match="归属冲突"):
        load_profile(_write(tmp_path, bad))


def test_empty_actions_rejected(tmp_path):
    bad = BASE.replace("actions: [argue]", "actions: []")
    with pytest.raises(ProfileError, match="actions 不能为空"):
        load_profile(_write(tmp_path, bad))


# ---------------- 模型：空即不可派活 ----------------

def test_missing_model_blocks_dispatch(tmp_path):
    yaml_text = """
profile: t
models: {}
agents: [{id: a1, roles: [r1]}]
roles: [{name: r1, agent: a1, actions: [argue]}]
"""
    prof = load_profile(_write(tmp_path, yaml_text))
    d = prof.deployable(prof.roles["r1"])
    assert d["ok"] is False and d["code"] == "model_missing"


def test_unconfigured_model_field_blocks_dispatch(tmp_path):
    yaml_text = """
profile: t
models: {judge: {kind: judge, model: ""}}
agents: [{id: a1, model: judge, roles: [r1]}]
roles: [{name: r1, agent: a1, actions: [argue]}]
"""
    prof = load_profile(_write(tmp_path, yaml_text))
    d = prof.deployable(prof.roles["r1"])
    assert d["ok"] is False and d["code"] == "model_unconfigured"
    assert "为空" in d["reason"]


def test_role_model_overrides_agent(tmp_path):
    yaml_text = """
profile: t
models:
  deep: {kind: think, model: m1}
  fast: {kind: judge, model: m2}
agents: [{id: a1, model: deep, roles: [r1]}]
roles: [{name: r1, agent: a1, actions: [argue], model: fast}]
"""
    prof = load_profile(_write(tmp_path, yaml_text))
    assert prof.effective_model_key(prof.roles["r1"]) == "fast"
    assert prof.deployable(prof.roles["r1"])["model"]["kind"] == "judge"


# ---------------- 知识库三级挂载 ----------------

def test_knowledge_union_role_first_dedup(tmp_path):
    yaml_text = """
profile: t
models: {deep: {kind: think, model: m1}}
knowledge:
  - {name: k-role, kind: dir, path: kb}
  - {name: k-agent, kind: dir, path: kb}
  - {name: k-skill, kind: dir, path: kb}
skills:
  - {name: s1, knowledge: [k-skill]}
agents: [{id: a1, model: deep, roles: [r1], knowledge: [k-agent], skills: [s1]}]
roles: [{name: r1, agent: a1, actions: [argue], knowledge: [k-role]}]
"""
    prof = load_profile(_write(tmp_path, yaml_text))
    role = prof.roles["r1"]
    assert prof.effective_knowledge(role) == ["k-role", "k-agent", "k-skill"]
    assert prof.effective_skills(role) == ["s1"]


# ---------------- 认领 / 派活 / 建角色 ----------------

def _state(tmp_path: Path) -> PanelState:
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    return PanelState(str(src), state_path=str(tmp_path / "state.json"), hub=HubProbe(""))


def test_claim_is_idempotent_for_same_owner(tmp_path):
    st = _state(tmp_path)
    assert st.claim("r1", "a1")["ok"] is True
    assert st.claim("r1", "a1")["ok"] is True
    snap = st.snapshot()
    assert snap["roles"][0]["state"] == "claimed"


def test_agent_role_views_carry_runtime_state(tmp_path):
    """agents[].role_views[].state 要与顶层 roles[].state 一致：前端堆叠图与状态筛选读它。"""
    st = _state(tmp_path)
    snap = st.snapshot()
    assert snap["agents"][0]["role_views"][0].get("state") == "idle"
    assert st.claim("r1", "a1")["ok"] is True
    snap = st.snapshot()
    assert snap["agents"][0]["role_views"][0].get("state") == "claimed"


def test_claim_blocks_second_agent(tmp_path):
    st = _state(tmp_path)
    st.profile.agents["a2"] = type(st.profile.agents["a1"])(
        id="a2", roles=["r2"], model="deep")
    st.profile.roles["r2"] = type(st.profile.roles["r1"])(
        name="r2", actions=["argue"], agent="a2")
    assert st.claim("r2", "a2")["ok"] is True
    res = st.claim("r2", "a1")
    assert res["ok"] is False
    assert res["code"] in ("not_in_agent", "occupied")


def test_inflight_limit(tmp_path):
    yaml_text = BASE.replace("    roles: [r1]",
                             "    roles: [r1, r2]\n    claim: {enabled: true, max_inflight: 1}")
    yaml_text += "  - {name: r2, agent: a1, actions: [argue]}\n"
    src = tmp_path / "p.yaml"
    src.write_text(yaml_text, encoding="utf-8")
    st = PanelState(str(src), state_path=str(tmp_path / "s.json"), hub=HubProbe(""))
    assert st.claim("r1", "a1")["ok"] is True
    res = st.claim("r2", "a1")
    assert res["ok"] is False and res["code"] == "inflight_limit"


def test_dispatch_rejects_unconfigured_model(tmp_path):
    yaml_text = """
profile: t
models: {fast: {kind: judge, model: ""}}
agents: [{id: a1, model: fast, roles: [r1]}]
roles: [{name: r1, agent: a1, actions: [argue]}]
"""
    src = tmp_path / "p.yaml"
    src.write_text(yaml_text, encoding="utf-8")
    st = PanelState(str(src), state_path=str(tmp_path / "s.json"), hub=HubProbe(""))
    res = st.dispatch("r1", "argue", {})
    assert res["ok"] is False and res["code"] == "model_unconfigured"


def test_dispatch_offline_hub_queues_locally(tmp_path):
    st = _state(tmp_path)
    res = st.dispatch("r1", "argue", {"x": 1})
    assert res["ok"] is True
    assert res["task"]["state"] == "queued"
    assert st.snapshot()["tasks"][-1]["params"] == {"x": 1}


def test_dispatch_rejects_unknown_action(tmp_path):
    st = _state(tmp_path)
    res = st.dispatch("r1", "nope", {})
    assert res["ok"] is False and res["code"] == "action_missing"


def test_create_role_writes_overlay_and_reloads(tmp_path):
    st = _state(tmp_path)
    res = st.create_role({"name": "r2", "agent": "a1", "actions": ["argue"],
                          "title": "临时分析"})
    assert res["ok"] is True
    assert "r2" in st.profile.roles
    assert st.profile.roles["r2"].agent == "a1"
    overlay = json.loads((tmp_path / "p.overlay.json").read_text(encoding="utf-8"))
    assert overlay["roles"][0]["name"] == "r2"
    # 再建一个同名角色：拒绝，overlay 不被写坏
    dup = st.create_role({"name": "r2", "agent": "a1", "actions": ["argue"]})
    assert dup["ok"] is False and dup["code"] == "role_exists"


def test_state_survives_reload(tmp_path):
    st = _state(tmp_path)
    st.claim("r1", "a1")
    st2 = PanelState(st.profile_path, state_path=str(tmp_path / "state.json"),
                     hub=HubProbe(""))
    assert st2.snapshot()["roles"][0]["state"] == "claimed"


# ---------------- HTTP ----------------

def test_panel_http_endpoints(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"),
                 require_token=False)
    srv.start_background()
    base = srv.url
    try:
        with urllib.request.urlopen(base + "/", timeout=5) as r:  # noqa: S310
            assert r.status == 200
            assert "管理面板" in r.read().decode("utf-8")
        with urllib.request.urlopen(base + "/api/panel", timeout=5) as r:  # noqa: S310
            data = json.loads(r.read().decode("utf-8"))
            assert data["counts"]["roles"] == 1
            assert data["roles"][0]["deployable"]["ok"] is True

        def post(path: str, body: dict) -> dict:
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode(), method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
                return json.loads(r.read().decode("utf-8"))

        assert post("/api/claim", {"role": "r1", "agent": "a1"})["ok"] is True
        assert post("/api/dispatch", {"role": "r1", "action": "argue"})["ok"] is True
        assert post("/api/release", {"role": "r1"})["ok"] is True
    finally:
        srv.stop()


def test_panel_token_required(tmp_path):
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"), token="t")
    srv.start_background()
    try:
        req = urllib.request.Request(srv.url + "/api/panel")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)  # noqa: S310
        assert e.value.code == 401
        # 页面读 ?token= 并附 X-Panel-Token；查询参数 token 也能直接鉴权
        with urllib.request.urlopen(srv.url + "/", timeout=5) as r:  # noqa: S310
            html = r.read().decode("utf-8")
            assert 'const TOKEN = PARAMS.get("token")' in html
            assert 'opt.headers["X-Panel-Token"] = TOKEN' in html
        with urllib.request.urlopen(srv.url + "/api/panel?token=t", timeout=5) as r:  # noqa: S310
            assert json.loads(r.read().decode("utf-8"))["ok"] is True
        req = urllib.request.Request(srv.url + "/api/panel",
                                     headers={"X-Panel-Token": "t"})
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            assert json.loads(r.read().decode("utf-8"))["ok"] is True
    finally:
        srv.stop()
