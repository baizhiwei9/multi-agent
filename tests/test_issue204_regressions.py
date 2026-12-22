# -*- coding: utf-8 -*-
"""issue #204 回归：Server Develop 密钥/基线、评审门槛、面板隔离与 Hub 持久化。"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from multi_agent import registry as reg_mod
from multi_agent.hub import Hub
from multi_agent.integrations import code_review as CR
from multi_agent.integrations import server_develop as SD
from multi_agent.integrations.dsh_subagents import DSHChatSession, DSHSubagentRunner
from multi_agent.observability import usage_store
from multi_agent.panel.inventory import HubProbe, PanelState
from multi_agent.panel.server_develop import ServerDevelopManager
from multi_agent.panel.workspace import WorkspaceState
from multi_agent.store import TaskStore

ROOT = Path(__file__).resolve().parents[1]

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


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, check=True)
    return proc.stdout


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "Test")


def _workspace(tmp_path: Path) -> Path:
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: 园区管理台
apps:
  - id: app1
    title: 基础部门
    profile: {src}
""", encoding="utf-8")
    return ws


# ---------------- Server Develop：密钥过滤 / 基线 / 扫描拒绝 ----------------

def test_prepare_repo_filters_ignored_and_sensitive_files(tmp_path):
    src = tmp_path / "src"
    _init_repo(src)
    (src / ".gitignore").write_text("config/llm.local.json\n.secrets/\n", encoding="utf-8")
    (src / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (src / "cert.pem").write_text("dummy\n", encoding="utf-8")
    (src / "server.key").write_text("dummy\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "base")
    # 被 gitignore 的密钥（git add -A 不会跟踪）也不能被 copytree 式复制
    (src / "config").mkdir()
    (src / "config" / "llm.local.json").write_text('{"token": "secret"}', encoding="utf-8")
    (src / ".secrets").mkdir()
    (src / ".secrets" / "token.txt").write_text("secret", encoding="utf-8")

    work = tmp_path / "work"
    res = SD.prepare_repo(str(src), str(work))
    assert res["ok"] is True
    assert res["baseline_sha"] and len(res["baseline_sha"]) == 40
    assert (work / "app.py").is_file()
    assert (work / ".gitignore").is_file()
    for forbidden in ("config/llm.local.json", ".secrets/token.txt",
                      "cert.pem", "server.key"):
        assert not (work / forbidden).exists(), forbidden
    # 基线 commit 存在，后续评审有固定起点
    assert _git(work, "rev-parse", "HEAD").strip() == res["baseline_sha"]


def test_packaged_files_filters_sensitive_tracked_files(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "server.key").write_text("dummy\n", encoding="utf-8")
    (repo / "config").mkdir()
    (repo / "config" / "llm.local.json").write_text("{}", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")

    files = {p.as_posix() for p in SD._packaged_files(repo)}
    assert "app.py" in files
    assert not any(name.endswith(("server.key", "llm.local.json")) for name in files)


def test_publish_refuses_when_secret_scan_hits(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "app.py").write_text(
        'TOKEN = "' + "sk-" + "a" * 24 + '"\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    review_file = tmp_path / "review.json"
    test_file = tmp_path / "pytest-result.txt"
    review_file.write_text("{}", encoding="utf-8")
    test_file.write_text("1 passed", encoding="utf-8")
    run = {"requirement": "x",
           "rounds": [{"review": {"artifact": str(review_file)},
                       "test": {"artifact": str(test_file)}}],
           "source_repo": str(repo),
           "developer_kind": "demo", "call_graph": {}}
    with pytest.raises(RuntimeError, match="密钥扫描未通过"):
        SD._publish(repo, tmp_path / "out", run)
    # 命中密钥时连 release 目录都不应落盘，避免补丁/报告带出敏感内容
    assert not (tmp_path / "out" / "release").exists()


def test_review_uses_baseline_sha_for_cumulative_workspace(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    round_dir = tmp_path / "round"
    captured = {}

    def fake_review(params):
        captured.update(params)
        return {"ok": True, "verdict": "pass", "decision": "pass",
                "counts": {}, "findings": [], "stats": {}, "notes": []}

    monkeypatch.setattr(SD.REVIEW, "review", fake_review)
    SD._review(repo, round_dir, "deadbeef" * 5)
    assert captured["repo_root"] == str(repo)
    assert captured["mode"] == "workspace"
    assert captured["base"] == "deadbeef" * 5
    assert (round_dir / "code_review.json").is_file()


def test_collect_changes_with_base_sees_earlier_checkpoint(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("B = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()

    # 第一轮 checkpoint 改 a.py 并提交；第二轮只改 b.py（未提交）
    (repo / "a.py").write_text("A = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "round 1 checkpoint")
    (repo / "b.py").write_text("B = 2\n", encoding="utf-8")

    files, why = CR.collect_changes(repo, mode="workspace", base=base_sha)
    assert why == ""
    paths = {f.path for f in files}
    assert {"a.py", "b.py"} <= paths


# ---------------- code_review：未重跑语义发现保留但 soft ----------------

def test_llm_findings_without_rerun_are_kept_soft(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "app.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "app.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")

    def llm(_group, _diffs):
        return [{
            "path": "app.py", "code": "llm_logic_error", "severity": "error",
            "message": "add 应该是加法", "existing_code": "return a - b",
            "proof": {"command": "python3 -c 'print(\"proof-ok\")'",
                      "output": "proof-ok"},
        }]

    res = CR.review({"repo_root": str(repo), "executor": "serial",
                     "llm_review": llm})
    assert res["ok"] is True
    hit = [f for f in res["findings"] if f.get("code") == "llm_logic_error"]
    assert len(hit) == 1
    assert hit[0]["soft"] is True
    assert res["verdict"] == "pass"            # soft 不计入 verdict
    assert res["stats"]["proof"]["unverified"] >= 1


# ---------------- DSH 权限模式：显式值覆盖宿主环境，空值 pop ----------------

def test_dsh_permission_mode_overrides_or_pops_host_env(monkeypatch):
    monkeypatch.setenv("DSH_PERMISSION_MODE", "danger-full-access")

    chat = DSHChatSession(command=["dsh"], permission_mode="workspace-write")
    assert chat._env()["DSH_PERMISSION_MODE"] == "workspace-write"
    chat_unset = DSHChatSession(command=["dsh"])
    assert "DSH_PERMISSION_MODE" not in chat_unset._env()

    runner = DSHSubagentRunner(command=["dsh"], permission_mode="workspace-write")
    assert runner._env({})["DSH_PERMISSION_MODE"] == "workspace-write"
    runner_unset = DSHSubagentRunner(command=["dsh"])
    assert "DSH_PERMISSION_MODE" not in runner_unset._env({})


# ---------------- 面板公司/部门隔离 ----------------

def test_task_ownership_and_activity_are_isolated_per_company(tmp_path):
    company = tmp_path / "acme.yaml"
    company.write_text("""
profile: acme
title: Acme
kind: company
models:
  deep: {kind: think, model: m1}
default_model: deep
roles:
  - {name: "acme/r1", actions: [scan]}
""", encoding="utf-8")
    st = PanelState(str(company), state_path=str(tmp_path / "s.json"),
                    hub=HubProbe(""))
    own = {"id": "t1", "capability": "acme/r1", "action": "scan",
           "state": "running", "params": {"_app": "acme"}}
    other_app = {"id": "t2", "capability": "acme/r1", "action": "scan",
                 "state": "running", "params": {"_app": "other"}}
    other_prefix = {"id": "t3", "capability": "other/r1", "action": "scan",
                    "state": "running", "params": {}}
    assert st._task_owned_by_profile(own) is True
    assert st._task_owned_by_profile(other_app) is False
    assert st._task_owned_by_profile(other_prefix) is False
    assert [t["id"] for t in st._owned_hub_tasks([own, other_app, other_prefix])] == ["t1"]
    assert set(st._busy_by_role({"tasks": [own, other_app, other_prefix]})) == {"acme/r1"}
    rows = st._activity_rows([own, other_app, other_prefix])
    assert {r.get("id") for r in rows} == {"t1"}

    # 静态 profile 没有 _app 的旧任务只在自身角色命名空间内认领
    src = tmp_path / "p.yaml"
    src.write_text(BASE, encoding="utf-8")
    static = PanelState(str(src), state_path=str(tmp_path / "s2.json"),
                        hub=HubProbe(""))
    assert static._task_owned_by_profile(
        {"capability": "r1", "params": {}}) is True
    # 静态 profile 的历史任务没有 _app 时沿用旧行为
    assert static._task_owned_by_profile(
        {"capability": "legacy", "params": {}}) is True
    assert static._task_owned_by_profile(
        {"capability": "r1", "params": {"_app": "other"}}) is False


def test_company_create_role_and_live_only_dispatch_require_prefix(tmp_path):
    src = tmp_path / "acme.yaml"
    src.write_text("""
profile: acme
title: Acme
kind: company
models:
  deep: {kind: think, model: m1}
default_model: deep
roles:
  - {name: "acme/r1", actions: [scan]}
""", encoding="utf-8")

    class FakeHub:
        configured = True

        def __init__(self):
            self.calls = []

        def agents(self):
            return [{"agent_id": "a1", "alive": True,
                     "roles": [{"name": "other/r1", "actions": ["scan"]}]}]

        def submit(self, *a, **kw):
            self.calls.append((a, kw))
            return {}

    hub = FakeHub()
    st = PanelState(str(src), state_path=str(tmp_path / "s.json"), hub=hub)
    bad = st.create_role({"name": "helper", "agent": "a1", "actions": ["scan"]})
    assert bad["ok"] is False and bad["code"] == "bad_request"
    assert "acme/" in bad["error"]
    ok_prefix = st.create_role({"name": "acme/helper", "agent": "a1",
                                "actions": ["scan"]})
    assert ok_prefix["ok"] is False and ok_prefix["code"] == "agent_missing"

    dispatched = st._dispatch_live_only("other/r1", "scan", {}, "a1", "", "")
    assert dispatched["ok"] is False and dispatched["code"] == "role_missing"
    assert hub.calls == []


# ---------------- repo_root 允许根与符号链接逃逸 ----------------

def test_server_develop_repo_root_rejects_outside_and_symlink(tmp_path):
    ws = _workspace(tmp_path)
    mgr = ServerDevelopManager(workspace_source=str(ws),
                               config={"work_root": str(tmp_path / "sd-work")})
    inside = tmp_path / "repo_inside"
    inside.mkdir()
    resolved, err = mgr._resolve_repo_input(str(inside))
    assert err == "" and resolved == inside.resolve()

    outside = Path(tempfile.mkdtemp(prefix="sd-outside-"))
    try:
        (outside / "app.py").write_text("print('x')\n", encoding="utf-8")
        link = tmp_path / "escape_link"
        os.symlink(outside, link)

        res = mgr.preflight("x", str(outside), include_dsh=False)
        assert res["ok"] is False and "不在允许根内" in res["error"]
        sym = mgr.preflight("x", str(link), include_dsh=False)
        assert sym["ok"] is False and "不在允许根内" in sym["error"]
        started = mgr.start("x", repo_root=str(outside))
        assert started["ok"] is False and started["code"] == "repo_invalid"
    finally:
        shutil.rmtree(outside, ignore_errors=True)


# ---------------- WorkspaceState：租约锁 / 预留 / 显式校验 ----------------

def test_lease_resource_reserves_and_validates_target(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    st = WorkspaceState(str(ws))
    resources = [
        {"id": "r1", "roles": ["park/resource"], "companies": [], "in_use": 0,
         "alive": True, "available_slots": 1},
        {"id": "r2", "roles": ["park/resource"], "companies": [], "in_use": 0,
         "alive": True, "available_slots": 1},
    ]
    calls = []

    class FakeHub:
        configured = True

        def submit(self, capability, action, params, agent_id="", labels=None,
                   idempotency_key=""):
            calls.append((capability, action, params, agent_id))
            return {"id": "t", "state": "queued"}

    monkeypatch.setattr(st, "_resources", lambda: list(resources))
    monkeypatch.setattr(st, "_hub_for_resources", lambda: FakeHub())

    first = st.lease_resource("app1", "r1")
    assert first["ok"] is True and first["agent_id"] == "r1"
    # 本地已预留：并发/重复申请同一台立即被拒
    again = st.lease_resource("app1", "r1")
    assert again["ok"] is False and again["code"] == "resource_busy"
    # 自动选择会跳过被预留的 r1，落到 r2
    auto = st.lease_resource("app1")
    assert auto["ok"] is True and auto["agent_id"] == "r2"
    assert calls[0][3] == "r1" and calls[1][3] == "r2"

    resources.append({"id": "dead", "roles": ["park/resource"], "companies": [],
                      "in_use": 0, "alive": False, "available_slots": 1})
    dead = st.lease_resource("app1", "dead")
    assert dead["ok"] is False and dead["code"] == "resource_unavailable"
    resources.append({"id": "full", "roles": ["park/resource"], "companies": [],
                      "in_use": 0, "alive": True, "available_slots": 0})
    full = st.lease_resource("app1", "full")
    assert full["ok"] is False and full["code"] == "resource_busy"


def test_lease_resource_clears_reservation_when_hub_submit_fails(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    st = WorkspaceState(str(ws))
    resource = {"id": "r1", "roles": ["park/resource"], "companies": [],
                "in_use": 0, "alive": True, "available_slots": 1}

    class FailHub:
        configured = True

        def submit(self, *a, **kw):
            raise RuntimeError("hub down")

    monkeypatch.setattr(st, "_resources", lambda: [resource])
    monkeypatch.setattr(st, "_hub_for_resources", lambda: FailHub())
    out = st.lease_resource("app1")
    assert out["ok"] is False and out["code"] == "lease_failed"
    assert "r1" not in st._resource_leases


# ---------------- Hub / TaskStore：负载聚合、分页、回执审计 ----------------

def test_store_assigned_queries_and_non_terminal_pagination():
    store = TaskStore(":memory:")
    try:
        ids = []
        for i in range(1005):
            t, _ = store.create(capability="demo", action="echo", params={"i": i})
            ids.append(t["id"])
        store.update(ids[0], state="assigned", agent_id="a1", attempts=1)
        store.update(ids[1], state="assigned", agent_id="a1", attempts=1)
        store.update(ids[2], state="assigned", agent_id="a2", attempts=1)
        store.update(ids[3], state="succeeded")
        assert len(store.non_terminal_all()) == 1004
        assert store.assigned_load() == {"a1": 2, "a2": 1}
        assert {t["id"] for t in store.assigned_for_agent("a1")} == {ids[0], ids[1]}
    finally:
        store.close()


def test_late_result_from_previous_attempt_does_not_overwrite_applied_receipt():
    hub = Hub(db_path=":memory:")
    try:
        t, _ = hub.store.create(capability="r", action="a", params={})
        tid = t["id"]
        # A 第一轮超时回队列，B 第二轮成功（applied）
        hub.store.update(tid, state="assigned", agent_id="A", attempts=1)
        hub.store.update(tid, state="queued", agent_id=None)
        hub.store.update(tid, state="assigned", agent_id="B", attempts=2)
        hub.complete(tid, "B", True, result={"v": 2})
        applied = hub.store.receipts(method="result")
        assert len(applied) == 1 and applied[0]["status"] == "applied"

        # A 的迟到结果不能覆盖 B 的 applied 回执
        hub.complete(tid, "A", False, error={"code": "late", "message": "late"})
        rows = hub.store.receipts(method="result")
        assert any(r["status"] == "applied" and r["receipt"]["agent_id"] == "B"
                   for r in rows)
        assert any(r["status"] == "ignored_terminal" and r["receipt"]["agent_id"] == "A"
                   for r in rows)
        assert hub.store.get(tid)["state"] == "succeeded"

        # 同一提交者成功后重复提交，也不覆盖原 applied key
        hub.complete(tid, "B", False, error={"code": "late", "message": "dup"})
        rows = hub.store.receipts(method="result")
        applied_rows = [r for r in rows if r["status"] == "applied"]
        assert len(applied_rows) == 1
        assert applied_rows[0]["receipt"]["agent_id"] == "B"
    finally:
        hub.store.close()


# ---------------- registry：落盘失败回滚（含 reclaim 黑名单） ----------------

def test_registry_register_and_reclaim_rollback_on_persist_failure(tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    reg = reg_mod.Registry(persist_path=str(path))
    reg.register({"agent_id": "a1", "roles": [{"name": "r", "actions": ["x"]}]})

    def boom():
        raise reg_mod.RegistryPersistError("disk full")

    monkeypatch.setattr(reg, "_save_locked", boom)
    with pytest.raises(reg_mod.RegistryPersistError):
        reg.register({"agent_id": "a2", "roles": [{"name": "r", "actions": ["x"]}]})
    assert reg.get("a2") is None

    reg._save_locked = reg_mod.Registry._save_locked.__get__(reg, reg_mod.Registry)
    reg.revoke("a1")
    assert reg.is_revoked("a1") is True and reg.get("a1") is None
    monkeypatch.setattr(reg, "_save_locked", boom)
    with pytest.raises(reg_mod.RegistryPersistError):
        reg.register({"agent_id": "a1", "reclaim": True,
                      "roles": [{"name": "r", "actions": ["x"]}]})
    # 落盘失败不能把 reclaim 的摘除黑名单留在内存里
    assert reg.is_revoked("a1") is True
    assert reg.get("a1") is None


# ---------------- usage_store 默认目录 / UI 静态检查 ----------------

def test_usage_store_default_dir_is_home_cache(monkeypatch, tmp_path):
    monkeypatch.delenv("MULTI_AGENT_USAGE_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert usage_store.usage_dir() == tmp_path / ".cache" / "multi-agent" / "usage"


def test_ui_has_safe_inline_arg_encoding_and_diagnostics_detail():
    ui = (ROOT / "multi_agent" / "panel" / "ui.py").read_text(encoding="utf-8")
    assert "const jsq = s => esc(JSON.stringify" in ui
    assert "allowNotOk" in ui
    assert 'api("/api/diagnostics", null, {allowNotOk: true})' in ui
    assert "attach_commands && agent.attach_commands.custom" in ui
    assert "claimRole('${esc(" not in ui
