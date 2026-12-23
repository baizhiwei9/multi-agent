"""Server Develop：循环、评审/测试判定、发布包、园区页面接入。"""
from __future__ import annotations

import io
import json
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from multi_agent.integrations import server_develop_tools as TOOLS
from multi_agent.integrations.server_develop import DSHDeveloper, run_server_develop
from multi_agent.integrations.server_develop_graph import (build_call_graph,
                                                           write_call_graph)
from multi_agent.panel.server import PanelServer
from multi_agent.panel.server_develop import ServerDevelopManager

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "server_develop"
FIXTURE = EXAMPLE / "fixture"

BASE_PROFILE = """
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


def _ticket():
    return json.loads((FIXTURE / "ticket.json").read_text(encoding="utf-8"))


def _post_json(url: str, payload: dict):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def test_demo_run_publishes_patch_after_review_and_test(tmp_path):
    ticket = _ticket()
    out = tmp_path / "run"
    result = run_server_develop(
        requirement=ticket["requirement"],
        source_repo=str(FIXTURE / "repo"),
        out_dir=str(out),
        max_rounds=2,
        demo_edits=ticket["edits"],
        ticket_id=ticket["ticket_id"],
    )
    assert result["status"] == "published" and result["ok"] is True
    assert len(result["rounds"]) == 1
    r = result["rounds"][0]
    assert r["passed"] is True
    assert r["review"]["verdict"] == "pass"
    assert r["test"]["verdict"] == "pass"
    release = result["release"]
    assert Path(release["patch"]).is_file()
    assert Path(release["report"]).is_file()
    assert Path(release["manifest"]).is_file()
    archive = Path(release["archive"])
    assert archive.is_file() and archive.suffix == ".zip"
    assert release["archive_bytes"] == archive.stat().st_size
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        assert "app/server.py" in names
        assert "app/tests/test_server.py" in names
        assert "patch.diff" in names
        assert "release_report.md" in names
        assert "code_review.json" in names
        assert "call_graph.json" in names and "call_graph.md" in names
        assert "manifest.json" in names
        assert "SERVER_DEVELOP_USAGE.md" in names
        assert not any(name.startswith("app/.git/") for name in names)
        assert "/v1/player/logout" in zf.read("app/server.py").decode("utf-8")
    patch = Path(release["patch"]).read_text(encoding="utf-8")
    assert "/v1/player/logout" in patch
    assert '"/v1/player/ban", auth=True' in patch
    # 原始 fixture 不被修改
    source = (FIXTURE / "repo" / "server.py").read_text(encoding="utf-8")
    assert "/v1/player/logout" not in source
    manifest = json.loads(Path(release["manifest"]).read_text(encoding="utf-8"))
    assert manifest["review_verdict"] == "pass"
    assert manifest["developer_agents"] == 0
    assert all(item["sha256"] for item in manifest["files"])
    assert result["call_graph"]["nodes"]


class _ReworkDeveloper:
    kind = "fake"

    def __init__(self):
        self.rounds = 0

    def start(self):
        return {"ok": True, "session_id": "fake-session"}

    def fix(self, *, requirement, feedback, round_no, max_rounds):
        del requirement, feedback, max_rounds
        self.rounds += 1
        app = Path(self.repo) / "app.py"
        if round_no == 1:
            # 逻辑错 + 调试输出：评审和测试都应该拦住
            app.write_text('def add(a, b):\n    print("debug")\n    return a - b\n',
                           encoding="utf-8")
        else:
            app.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return {"ok": True, "summary": f"round {round_no} edit", "session_id": "fake-session"}

    def close(self):
        return None


def test_rework_loop_sends_findings_back_and_publishes_only_after_pass(tmp_path):
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (source / "tests" / "test_app.py").write_text(
        "from app import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8")
    made = []

    def factory(repo_root, out_dir):
        dev = _ReworkDeveloper()
        dev.repo = repo_root
        made.append((repo_root, out_dir))
        return dev

    result = run_server_develop(
        requirement="修正 add 并移除调试输出",
        source_repo=str(source),
        out_dir=str(tmp_path / "run"),
        max_rounds=3,
        developer_factory=factory,
    )
    assert len(made) == 1, result
    assert result["status"] == "published" and result["ok"] is True, {
        "status": result.get("status"), "ok": result.get("ok"),
        "phase": result.get("phase"), "error": result.get("error"),
        "rounds": [{"round": r.get("round"), "passed": r.get("passed"),
                    "decision": r.get("decision"),
                    "dev_error": (r.get("dev") or {}).get("error"),
                    "review": (r.get("review") or {}).get("verdict"),
                    "test": (r.get("test") or {}).get("verdict")}
                   for r in (result.get("rounds") or [])],
    }
    assert [r["round"] for r in result["rounds"]] == [1, 2]
    first, second = result["rounds"]
    assert first["passed"] is False
    assert first["decision"] == "rework"
    assert first["dev"]["changed_files"] == [{"status": "M", "path": "app.py"}]
    assert first["review"]["verdict"] in ("fail", "suspect")
    assert first["test"]["verdict"] == "fail"
    assert "评审" in first["feedback"] or "测试" in first["feedback"]
    assert second["passed"] is True
    assert second["review"]["verdict"] == "pass"
    assert second["test"]["verdict"] == "pass"
    # 两轮用的是同一个开发者/session（不新建会话）
    assert first["dev"]["session_id"] == second["dev"]["session_id"] == "fake-session"
    assert Path(result["release"]["manifest"]).is_file()


class _FakeChatSession:
    def __init__(self, **kwargs):
        del kwargs
        self.session_id = "root-session"
        self.prompts = []
        self.responses = []
        self._closed = False

    def start(self):
        return self

    def prompt(self, text, timeout_s=None):
        del timeout_s
        self.prompts.append(text)
        if self.responses:
            return self.responses.pop(0)
        return {"ok": False, "error": "no_scripted_response", "text": ""}

    def close(self):
        self._closed = True
        return 0


def _fake_session_factory(monkeypatch, responses):
    sessions = []

    def factory(**kwargs):
        session = _FakeChatSession(**kwargs)
        session.responses = list(responses)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        "multi_agent.integrations.dsh_subagents.DSHChatSession", factory)
    return sessions


def _supervisor_result(*, children=2, okay=True):
    started = [{"parentSessionId": "root-session",
                "childSessionId": f"child-{i}"} for i in range(1, children + 1)]
    finished = [{"childSessionId": f"child-{i}", "status": "ok",
                 "summary": f"child {i} done"} for i in range(1, children + 1)]
    return {"ok": okay, "text": "supervisor summary", "session_id": "root-session",
            "duration_ms": 10,
            "subagents": {"started": started, "finished": finished}}


def test_dsh_supervisor_must_delegate_to_native_subagents(tmp_path, monkeypatch):
    sessions = _fake_session_factory(monkeypatch, [_supervisor_result(children=2)])
    dev = DSHDeveloper(str(tmp_path))
    out = dev.fix(requirement="复杂需求", feedback="", round_no=1, max_rounds=2)
    assert out["ok"] is True
    assert out["direct_developer_agents"] == 2
    assert out["root_session_id"] == "root-session"
    assert "subagent" in sessions[0].prompts[0]
    assert "复杂度" in sessions[0].prompts[0]
    dev.close()


def test_dsh_supervisor_corrects_round_without_delegation(tmp_path, monkeypatch):
    empty = {"ok": True, "text": "did it myself", "session_id": "root-session",
             "duration_ms": 5, "subagents": {"started": [], "finished": []}}
    sessions = _fake_session_factory(
        monkeypatch, [empty, _supervisor_result(children=1)])
    dev = DSHDeveloper(str(tmp_path))
    out = dev.fix(requirement="复杂需求", feedback="", round_no=1, max_rounds=2)
    assert out["ok"] is True and out["direct_developer_agents"] == 1
    assert len(sessions[0].prompts) == 2
    assert "没有调用" in sessions[0].prompts[1]
    assert "subagent" in sessions[0].prompts[1]
    dev.close()


def test_dsh_supervisor_fails_if_no_subagents_after_correction(tmp_path, monkeypatch):
    empty = {"ok": True, "text": "still solo", "session_id": "root-session",
             "duration_ms": 5, "subagents": {"started": [], "finished": []}}
    _fake_session_factory(monkeypatch, [empty, empty])
    dev = DSHDeveloper(str(tmp_path))
    out = dev.fix(requirement="复杂需求", feedback="", round_no=1, max_rounds=2)
    assert out["ok"] is False
    assert out["error"] == "supervisor_no_subagents"
    dev.close()


def test_call_graph_shows_supervisor_children_rework_and_publish():
    run = {
        "id": "run-1", "requirement": "多 Agent 开发", "status": "published",
        "ok": True, "developer_kind": "dsh", "session_id": "root-session",
        "max_rounds": 3,
        "rounds": [
            {"round": 1, "passed": False, "decision": "rework",
             "dev": {"ok": True, "method": "dsh", "session_id": "root-session",
                     "root_session_id": "root-session",
                     "changed_files": [{"path": "a.py"}], "summary": "sup1",
                     "subagents": {"started": [
                         {"parentSessionId": "root-session", "childSessionId": "c1"},
                         {"parentSessionId": "root-session", "childSessionId": "c2"}],
                         "finished": [
                         {"childSessionId": "c1", "status": "ok", "summary": "d1"},
                         {"childSessionId": "c2", "status": "ok", "summary": "d2"}]}},
             "review": {"verdict": "fail", "counts": {"error": 1}, "findings": []},
             "test": {"verdict": "fail", "passed": 0, "failed": 1, "errors": 0}},
            {"round": 2, "passed": True, "decision": "pass",
             "dev": {"ok": True, "method": "dsh", "session_id": "root-session",
                     "root_session_id": "root-session",
                     "changed_files": [{"path": "a.py"}], "summary": "sup2",
                     "subagents": {"started": [
                         {"parentSessionId": "root-session", "childSessionId": "c3"}],
                         "finished": [
                         {"childSessionId": "c3", "status": "ok", "summary": "d3"}]}},
             "review": {"verdict": "pass", "counts": {"error": 0}, "findings": []},
             "test": {"verdict": "pass", "passed": 1, "failed": 0, "errors": 0}},
        ],
        "release": {"archive": "x.zip"},
    }
    graph = build_call_graph(run)
    assert graph["developer_agents"] == 3
    assert graph["agents_by_round"] == {"1": 2, "2": 1}
    ids = {n["id"] for n in graph["nodes"]}
    assert {"r1:supervisor:plan", "r1:supervisor:aggregate", "r1:review",
            "r1:test", "r1:gate", "r2:supervisor:plan", "publish"} <= ids
    edges = {(e["from"], e["to"], e["label"]) for e in graph["edges"]}
    assert ("r1:gate", "r2:supervisor:plan", "打回修复") in edges
    assert ("r2:gate", "publish", "通过") in edges
    assert sum(1 for n in graph["nodes"] if n["kind"] == "developer") == 3
    assert all("level" in n for n in graph["nodes"])
    assert any(e["label"] == "汇总" for e in graph["edges"])


def test_call_graph_artifacts_written(tmp_path):
    run = {"id": "r", "requirement": "x", "status": "published", "ok": True,
           "rounds": [{"round": 1, "passed": True, "decision": "pass",
                       "dev": {"ok": True, "method": "demo",
                               "changed_files": [{"path": "a"}],
                               "summary": "demo", "subagents": {}},
                       "review": {"verdict": "pass", "findings": []},
                       "test": {"verdict": "pass", "passed": 1, "failed": 0,
                                "errors": 0}}],
           "release": {}}
    info = write_call_graph(run, str(tmp_path))
    assert Path(info["json"]).is_file()
    assert Path(info["md"]).is_file()
    data = json.loads(Path(info["json"]).read_text(encoding="utf-8"))
    assert data["developer_agents"] == 0
    assert "publish" in {n["id"] for n in data["nodes"]}


def test_no_changes_fails_without_publish(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("x = 1\n", encoding="utf-8")

    class Noop:
        kind = "fake"

        def start(self):
            return {"ok": True}

        def fix(self, **kwargs):
            return {"ok": True, "summary": "nothing"}

        def close(self):
            return None

    result = run_server_develop(
        requirement="不要改任何文件",
        source_repo=str(source),
        out_dir=str(tmp_path / "run"),
        max_rounds=2,
        developer_factory=lambda repo, out: Noop(),
    )
    assert result["status"] == "failed" and result["ok"] is False
    assert "没有产生任何文件改动" in result["error"]
    assert not (tmp_path / "run" / "release" / "manifest.json").exists()


def test_preflight_infers_external_toolchains_from_requirement_and_repo():
    base = TOOLS.analyze(str(FIXTURE / "repo"), "")
    base_ids = {t["id"] for t in base["tools"]}
    assert {"git", "python", "pytest", "dsh"} <= base_ids
    assert "pyinstaller" not in base_ids
    assert next(t for t in base["tools"] if t["id"] == "git")["essential"] is True

    exe = TOOLS.analyze(str(FIXTURE / "repo"), "把项目生成 Windows exe")
    exe_ids = {t["id"] for t in exe["tools"]}
    assert {"pyinstaller", "python"} <= exe_ids
    assert "windows_exe" in exe["targets"]
    pyinstaller = next(t for t in exe["tools"] if t["id"] == "pyinstaller")
    assert pyinstaller["auto_install"] is True
    assert pyinstaller["install_command"]
    assert pyinstaller["essential"] is False

    android = TOOLS.analyze(str(FIXTURE / "repo"), "生成 Android APK")
    android_ids = {t["id"] for t in android["tools"]}
    assert {"java", "gradle", "android_sdk"} <= android_ids
    assert "android_apk" in android["targets"]
    assert all(not t["auto_install"] for t in android["tools"]
               if t["id"] in {"java", "gradle", "android_sdk"})

    docker = TOOLS.analyze(str(FIXTURE / "repo"), "构建 Docker 镜像")
    assert "docker" in {t["id"] for t in docker["tools"]}


def test_start_blocks_on_missing_preflight_and_accepts_explicit_skip(tmp_path, monkeypatch):
    mgr = ServerDevelopManager(
        workspace_source=str(tmp_path / "ws.yaml"),
        config={"work_root": str(tmp_path / "runs")})
    missing = {"ok": False, "error": "", "missing": ["pyinstaller"],
               "tools": [{"id": "pyinstaller", "found": False}]}
    mgr.preflight = lambda requirement="", repo_root="", **kwargs: missing  # type: ignore[method-assign]
    res = mgr.start("x", demo=True)
    assert res["ok"] is False and res["code"] == "preflight_missing"
    assert res["preflight"]["missing"] == ["pyinstaller"]

    def fake_run(**kwargs):
        return {"ok": True, "status": "published", "requirement": kwargs["requirement"],
                "rounds": [], "release": {}}

    monkeypatch.setattr(
        "multi_agent.panel.server_develop.SD.run_server_develop", fake_run)
    res2 = mgr.start("x", demo=True, accept_missing=True)
    assert res2["ok"] is True and res2.get("run_id")

    mgr.preflight = lambda requirement="", repo_root="", **kwargs: {
        "ok": False, "error": "", "missing": ["git"],
        "essential_missing": ["git"], "tools": []}
    res3 = mgr.start("x", demo=True, accept_missing=True)
    assert res3["ok"] is False and res3["code"] == "preflight_missing"
    assert res3["essential_missing"] == ["git"]


def test_preflight_install_rejects_unknown_tool_and_skips_installed():
    analysis = TOOLS.analyze(str(FIXTURE / "repo"), "")
    unknown = TOOLS.install_tools(["not-registered"], analysis)
    assert unknown["ok"] is False
    assert "不在当前前置检查清单" in unknown["results"][0]["error"]
    skipped = TOOLS.install_tools(["git"], analysis)
    assert skipped["results"]
    assert skipped["results"][0]["ok"] is True
    assert skipped["results"][0]["skipped"] == "已经安装"


def test_preflight_install_runs_only_declared_install_commands():
    analysis = {"tools": [{
        "id": "fake-package", "found": False,
        "install_command": [sys.executable, "-c", "print('installed fake')"],
    }]}
    res = TOOLS.install_tools(["fake-package"], analysis)
    assert res["ok"] is True
    assert res["results"][0]["ok"] is True
    assert "installed fake" in res["results"][0]["output"]


def test_panel_has_server_develop_page_and_can_start_demo(tmp_path):
    profile = tmp_path / "p.yaml"
    profile.write_text(BASE_PROFILE, encoding="utf-8")
    state = tmp_path / "state"
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: demo
apps:
  - id: app1
    title: 部门一
    profile: {profile}
server_develop:
  enabled: true
  repo_root: {FIXTURE / "repo"}
  demo_ticket: {FIXTURE / "ticket.json"}
  work_root: {tmp_path / "sd-runs"}
  max_rounds: 2
""", encoding="utf-8")
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    try:
        with urllib.request.urlopen(srv.url + "/", timeout=5) as r:  # noqa: S310
            page = r.read().decode()
        assert "Server Develop" in page and "/server-develop" in page
        with urllib.request.urlopen(srv.url + "/server-develop", timeout=5) as r:  # noqa: S310
            develop_page = r.read().decode()
        assert "开始开发" in develop_page and "代码评审" in develop_page
        assert "test-gate" in develop_page and "前置检查" in develop_page
        code, pre = _post_json(
            srv.url + "/api/server-develop/preflight",
            {"requirement": "给封禁接口加鉴权", "repo_root": str(FIXTURE / "repo")})
        assert code == 200 and pre["ok"] in (True, False)
        assert any(t["id"] == "git" for t in pre["tools"])
        code, pre_install = _post_json(
            srv.url + "/api/server-develop/install",
            {"tool_ids": ["git"], "requirement": "", "repo_root": str(FIXTURE / "repo")})
        assert code == 200 and pre_install["ok"] is True
        code, data = _post_json(srv.url + "/api/server-develop/start",
                                {"requirement": "", "demo": True, "max_rounds": 2})
        assert code == 200 and data["ok"] is True
        run_id = data["run_id"]
        final = None
        for _ in range(300):
            time.sleep(0.2)
            with urllib.request.urlopen(
                    srv.url + "/api/server-develop/run/" + run_id, timeout=5) as r:  # noqa: S310
                got = json.loads(r.read().decode())
            final = got["run"]
            if final.get("status") not in ("queued", "preparing", "running",
                                           "reworking", "publishing"):
                break
        assert final and final["status"] == "published"
        assert final["rounds"][0]["passed"] is True
        assert final["release"]["ok"] is True
        with urllib.request.urlopen(
                srv.url + "/api/server-develop/download/" + run_id,
                timeout=5) as dl:  # noqa: S310
            assert dl.status == 200
            assert dl.headers.get("Content-Type") == "application/zip"
            payload = dl.read()
        assert payload[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            names = zf.namelist()
            assert "app/server.py" in names
            assert "call_graph.json" in names
        with urllib.request.urlopen(srv.url + "/api/server-develop/runs",
                                    timeout=5) as r:  # noqa: S310
            runs = json.loads(r.read().decode())["runs"]
        assert runs and runs[0]["id"] == run_id
    finally:
        srv.stop()


def test_panel_start_returns_preflight_choice_without_starting(tmp_path):
    profile = tmp_path / "p.yaml"
    profile.write_text(BASE_PROFILE, encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: demo
apps:
  - id: app1
    title: 部门一
    profile: {profile}
server_develop:
  enabled: true
  repo_root: {FIXTURE / "repo"}
  work_root: {tmp_path / "sd-runs"}
""", encoding="utf-8")
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    try:
        manager = srv.workspace.server_develop_manager()
        original = manager.preflight
        manager.preflight = lambda requirement="", repo_root="", **kwargs: {  # type: ignore[method-assign]
            "ok": False, "error": "", "missing": ["android_sdk"],
            "tools": [{"id": "android_sdk", "found": False,
                       "install_hint": "安装 Android SDK"}],
        }
        code, data = _post_json(
            srv.url + "/api/server-develop/start",
            {"requirement": "生成 APK", "demo": True})
        manager.preflight = original
        assert code == 409 and data["code"] == "preflight_missing"
        assert data["preflight"]["missing"] == ["android_sdk"]
    finally:
        srv.stop()


def test_panel_hides_server_develop_when_disabled(tmp_path):
    profile = tmp_path / "p.yaml"
    profile.write_text(BASE_PROFILE, encoding="utf-8")
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: demo
apps:
  - id: app1
    title: 部门一
    profile: {profile}
server_develop: false
""", encoding="utf-8")
    srv = PanelServer(workspace=str(ws), port=0, require_token=False)
    srv.start_background()
    try:
        with urllib.request.urlopen(srv.url + "/", timeout=5) as r:  # noqa: S310
            page = r.read().decode()
        assert "/server-develop" not in page
        try:
            urllib.request.urlopen(srv.url + "/server-develop", timeout=5)  # noqa: S310
        except urllib.error.HTTPError as e:
            assert e.code == 404
        else:
            raise AssertionError("server-develop 应被隐藏")
    finally:
        srv.stop()
