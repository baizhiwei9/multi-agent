"""外部命令绑定器（attach / binder）与面板注册窗口。"""
from __future__ import annotations

import json
import os
import sys
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from multi_agent.cli import main as cli_main
from multi_agent.client import HubClient, HubError
from multi_agent.external import (CommandAgent, DEFAULT_CLAUDE_COMMAND,
                                  build_task_input, parse_command_output)
from multi_agent.panel.inventory import HubProbe, PanelState
from multi_agent.panel.server import PanelServer
from multi_agent.panel.teams import build_attach_command, discover_teams
from multi_agent.panel.profile import load_profile
from multi_agent.server import HubServer

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "config" / "profiles"
TOKEN = "attach-token"


# ---------------- 命令输出整理 / 输入构造 ----------------

def test_parse_command_output_claude_result_fenced_and_plain():
    out = parse_command_output('{"result": "final answer", "cost": 1}')
    assert out["text"] == "final answer"
    assert out["raw"]["cost"] == 1

    fenced = '说明\n```json\n{"decision": "pass", "score": 3}\n```\n'
    assert parse_command_output(fenced) == {"decision": "pass", "score": 3}

    assert parse_command_output("just text") == {"text": "just text"}
    assert parse_command_output("   ") == {"text": ""}
    assert parse_command_output("[1, 2]") == {"items": [1, 2]}
    # 关闭 JSON 解析时整段作为 text
    assert parse_command_output('{"a": 1}', parse_json=False) == {"text": '{"a": 1}'}


def test_build_task_input_modes():
    params = {"topic": "半导体", "n": 2}
    prompt = build_task_input("analyst", "brief", params, task_id="t1", agent_id="cc")
    assert "analyst" in prompt and "brief" in prompt and "半导体" in prompt
    assert "t1" in prompt
    raw = build_task_input("analyst", "brief", params, task_id="t1",
                           agent_id="cc", prompt_mode="json")
    payload = json.loads(raw)
    assert payload["capability"] == "analyst"
    assert payload["action"] == "brief"
    assert payload["params"] == params


# ---------------- CommandAgent 端到端 ----------------

@pytest.fixture
def server():
    s = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    s.start_background()
    yield s
    s.stop()


def test_command_agent_registers_dispatches_and_returns_result(server):
    script = (
        "import json, os, sys\n"
        "raw = sys.stdin.read()\n"
        "print(json.dumps({'result': os.environ['MULTI_AGENT_ACTION'] + '|' + raw}))\n"
    )
    agent = CommandAgent(
        server.url, "cc-1", [{"name": "analyst", "actions": ["brief"]}],
        [sys.executable, "-c", script], token=TOKEN,
        concurrency=2, slots=3, model="claude-sonnet", model_kind="think",
        models=["claude-sonnet", "claude-haiku"], meta={"via": "attach"})
    info = agent.start()
    try:
        assert info["agent_id"] == "cc-1"
        client = HubClient(server.url, token=TOKEN)
        live = {a["agent_id"]: a for a in client.agents()["agents"]}
        reg = live["cc-1"]
        assert reg["alive"] is True
        assert reg["slots"] == 3 and reg["model"] == "claude-sonnet"
        assert reg["model_kind"] == "think"
        assert reg["models"] == ["claude-sonnet", "claude-haiku"]

        task = client.submit("analyst", "brief", {"topic": "半导体"},
                             wait=True, timeout_s=8)
        assert task["state"] == "succeeded"
        result = task["result"]
        assert result["text"].startswith("brief|")
        assert "半导体" in result["text"]
        assert result["raw"]["result"] == result["text"]
        assert result["duration_ms"] >= 0
    finally:
        agent.stop()


def test_command_agent_nonzero_exit_becomes_handler_error(server):
    agent = CommandAgent(
        server.url, "cc-bad", [{"name": "analyst", "actions": ["brief"]}],
        [sys.executable, "-c",
         "import sys; sys.stderr.write('bad input'); sys.exit(3)"],
        token=TOKEN, poll_wait=1)
    agent.start()
    try:
        task = HubClient(server.url, token=TOKEN).submit(
            "analyst", "brief", {}, wait=True, timeout_s=8)
        assert task["state"] == "failed"
        text = json.dumps(task.get("error"), ensure_ascii=False)
        assert "外部命令退出码 3" in text and "bad input" in text
    finally:
        agent.stop()


def test_command_agent_missing_command_and_timeout(server):
    missing = CommandAgent(
        server.url, "cc-missing", [{"name": "r", "actions": ["a"]}],
        ["definitely-not-a-real-command-xyz"], token=TOKEN, poll_wait=1)
    missing.start()
    try:
        task = HubClient(server.url, token=TOKEN).submit(
            "r", "a", {}, wait=True, timeout_s=8)
        assert task["state"] == "failed"
        assert "外部命令不存在" in json.dumps(task.get("error"), ensure_ascii=False)
    finally:
        missing.stop()

    slow = CommandAgent(
        server.url, "cc-slow", [{"name": "r", "actions": ["slow"]}],
        [sys.executable, "-c", "import time; time.sleep(3)"],
        token=TOKEN, timeout_s=0.3, poll_wait=1)
    slow.start()
    try:
        task = HubClient(server.url, token=TOKEN).submit(
            "r", "slow", {}, wait=True, timeout_s=8)
        assert task["state"] == "failed"
        assert "外部命令超时" in json.dumps(task.get("error"), ensure_ascii=False)
    finally:
        slow.stop()


# ---------------- CLI attach / binder ----------------

def test_cli_attach_help_and_arguments(monkeypatch, capsys):
    with pytest.raises(SystemExit) as e:
        cli_main(["attach", "--help"])
    assert e.value.code == 0
    help_text = capsys.readouterr().out
    assert "multi-agent attach" in help_text and "--command" in help_text
    assert "--no-json" in help_text

    captured = {}

    class FakeCommandAgent:
        def __init__(self, hub, agent_id, roles, command, **kwargs):
            captured.update({"hub": hub, "id": agent_id, "roles": roles,
                             "command": command, **kwargs})
            self.command = [command] if isinstance(command, str) else list(command)
            self.runtime = types.SimpleNamespace(
                manifest=lambda: [{"name": "r", "actions": ["a"]}])
            self.stopped = False

        def start(self):
            return {"agent_id": self.id if hasattr(self, "id") else "cc-cli"}

        def stop(self):
            self.stopped = True

    monkeypatch.setattr("multi_agent.external.CommandAgent", FakeCommandAgent)
    monkeypatch.setattr("multi_agent.cli.time.sleep",
                        lambda _s: (_ for _ in ()).throw(KeyboardInterrupt()))

    rc = cli_main([
        "binder", "--hub", "http://127.0.0.1:9", "--id", "cc-cli",
        "--role", "r:a,b:desc", "--token", "tk",
        "--models", "m1, m2", "--model", "m1", "--model-kind", "think",
        "--slots", "4", "--concurrency", "2", "--label", "team=debate",
        "--input", "json", "--no-json", "--timeout", "12",
    ])
    assert rc == 0
    assert captured["hub"] == "http://127.0.0.1:9"
    assert captured["id"] == "cc-cli"
    assert captured["roles"] == [{"name": "r", "actions": ["a", "b"],
                                  "description": "desc"}]
    assert captured["command"] == DEFAULT_CLAUDE_COMMAND
    assert captured["token"] == "tk"
    assert captured["models"] == ["m1", "m2"]
    assert captured["model"] == "m1" and captured["model_kind"] == "think"
    assert captured["slots"] == 4 and captured["concurrency"] == 2
    assert captured["labels"] == {"team": "debate"}
    assert captured["prompt_mode"] == "json" and captured["parse_json"] is False
    assert captured["timeout_s"] == 12


# ---------------- 团队目录 / attach 命令 ----------------

def test_discover_teams_includes_real_profiles_and_commands():
    paths = [str(PROFILES / f"{n}.yaml") for n in
             ("debate_stock", "balance_ai", "meeting")]
    teams = discover_teams(paths, hub_url="http://hub.local:8787",
                           live_agents=[{"agent_id": "research-a", "alive": True,
                                         "in_use": 0, "available_slots": 1}])
    by_id = {t["id"]: t for t in teams}
    assert {"debate_stock", "balance_ai", "meeting"} <= set(by_id)
    debate = by_id["debate_stock"]
    assert debate["total_agents"] == 5
    assert debate["online_agents"] == 1
    agent = next(a for a in debate["agents"] if a["id"] == "research-a")
    assert agent["alive"] is True and agent["available_slots"] == 1
    cmd = agent["attach_command"]
    assert cmd.startswith("multi-agent attach --hub http://hub.local:8787 --id research-a")
    assert "--role " in cmd and "--command " in cmd
    assert "claude -p --output-format json" in cmd
    assert '--token "$MULTI_AGENT_TOKEN"' in cmd
    assert "research-b" in {a["id"] for a in debate["agents"]}
    assert any(t["id"] == "meeting" for t in teams)


def test_build_attach_command_uses_profile_hub_and_effective_model():
    prof = load_profile(str(PROFILES / "meeting.yaml"))
    agent = prof.agents["meeting-analysis"]
    cmd = build_attach_command(prof, agent, "")
    assert f"--hub {prof.hub['url']}" in cmd
    assert f"--id {agent.id}" in cmd
    assert "--slots 2" in cmd and "--concurrency 2" in cmd
    assert "--model" in cmd  # 有可用模型档位时带上模型


# ---------------- 面板：接 Hub / 团队登记 / HTTP ----------------

class FakeHub:
    def __init__(self):
        self.url = ""
        self.token = ""
        self.offline = False

    @property
    def configured(self):
        return bool(self.url)

    def agents(self):
        if not self.url:
            return None
        return [{"agent_id": "research-a", "alive": True,
                 "in_use": 0, "available_slots": 2}]

    def snapshot(self):
        return {"configured": self.configured, "online": self.configured,
                "offline": False, "agents": self.agents() or [], "tasks": [],
                "error": "" if self.configured else "未配置"}


def test_panel_connect_hub_persists_url_only_and_lists_teams(tmp_path, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_TOKEN", raising=False)
    state_path = tmp_path / "state.json"
    hub = FakeHub()
    st = PanelState(str(PROFILES / "debate_stock.yaml"),
                    state_path=str(state_path), hub=hub)
    assert st.connect_hub("ftp://bad")["code"] == "bad_request"
    res = st.connect_hub("http://hub.example:8787/", "secret-token-xyz")
    assert res["ok"] is True
    assert res["hub"]["url"] == "http://hub.example:8787"
    assert res["hub"]["token_set"] is True and res["hub"]["online"] is True
    # token 不进状态文件，也不回显
    raw = state_path.read_text(encoding="utf-8")
    assert "secret-token-xyz" not in raw
    assert "http://hub.example:8787" in raw
    snap = st.snapshot()
    assert snap["hub"]["url"] == "http://hub.example:8787"
    assert snap["hub"]["token_set"] is True
    assert "secret-token-xyz" not in json.dumps(snap, ensure_ascii=False)

    teams = st.teams()
    ids = {t["id"] for t in teams}
    assert {"debate_stock", "balance_ai", "meeting"} <= ids
    debate = next(t for t in teams if t["id"] == "debate_stock")
    assert debate["online_agents"] == 1
    assert debate["hub_url"] == "http://hub.example:8787"

    reg = st.register_team("meeting")
    assert reg["ok"] is True and reg["team"]["registered"] is True
    assert "attach" in reg["note"]
    assert st.register_team("meeting")["idempotent"] is True
    assert st.register_team("nope")["code"] == "team_missing"
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["registered_teams"] == ["meeting"]

    # 重启后：URL 保留，token 不保留（只从 env 读）
    st2 = PanelState(str(PROFILES / "debate_stock.yaml"),
                     state_path=str(state_path))
    assert st2.hub.url == "http://hub.example:8787"
    assert st2.hub.token == ""
    assert st2.snapshot()["registered_teams"] == ["meeting"]


def test_panel_http_teams_hub_and_register_routes(tmp_path):
    srv = PanelServer(profile_path=str(PROFILES / "debate_stock.yaml"),
                      state_path=str(tmp_path / "s.json"),
                      host="127.0.0.1", port=0, require_token=False)
    srv.start_background()
    try:
        code, data = _http(srv.url + "/api/teams")
        assert code == 200 and data["ok"] is True
        assert {"debate_stock", "meeting"} <= {t["id"] for t in data["teams"]}

        code, data = _http(srv.url + "/api/hub", "POST",
                           {"url": "not-a-url", "token": "x"})
        assert code == 400 and data["code"] == "bad_request"

        # 指向本机未监听端口：URL 保存成功，探测显示离线
        code, data = _http(srv.url + "/api/hub", "POST",
                           {"url": "http://127.0.0.1:1", "token": "tok-http"})
        assert code == 200 and data["ok"] is True
        assert data["hub"]["url"] == "http://127.0.0.1:1"
        assert data["hub"]["online"] is False
        assert "tok-http" not in json.dumps(data, ensure_ascii=False)

        code, data = _http(srv.url + "/api/teams/register", "POST",
                           {"team_id": "debate_stock"})
        assert code == 200 and data["team"]["registered"] is True
        cmds = [a["attach_command"] for a in data["team"]["agents"]]
        assert cmds and all("multi-agent attach" in c for c in cmds)

        code, data = _http(srv.url + "/api/teams/register", "POST",
                           {"team_id": "missing-team"})
        assert code == 404 and data["code"] == "team_missing"

        code, panel = _http(srv.url + "/api/panel")
        assert code == 200
        assert panel["hub"]["url"] == "http://127.0.0.1:1"
        assert panel["registered_teams"] == ["debate_stock"]
    finally:
        srv.stop()


def _http(url, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


# ---------------- 多运行时（Claude / Codex / 龙虾 / Hermes / DSH / 自定义） ----------------

def test_attach_presets_cover_all_requested_runtimes():
    from multi_agent.external import ATTACH_PRESETS, resolve_attach_preset
    assert {"claude", "codex", "openclaw", "hermes", "dsh", "custom"} <= set(ATTACH_PRESETS)
    assert resolve_attach_preset("lobster")[0] == "openclaw"
    assert resolve_attach_preset("龙虾")[0] == "openclaw"
    assert resolve_attach_preset("deepseek-harness")[0] == "dsh"
    assert resolve_attach_preset("claude-code")[0] == "claude"
    with pytest.raises(ValueError):
        resolve_attach_preset("not-a-runtime")
    # Claude 兼容默认值不变
    assert ATTACH_PRESETS["claude"]["command"] == DEFAULT_CLAUDE_COMMAND


def test_parse_command_output_jsonl_codex():
    stream = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        json.dumps({"type": "item.completed",
                    "item": {"type": "agent_message", "text": "第一段"}}),
        json.dumps({"type": "item.completed",
                    "item": {"type": "agent_message", "text": "最终答案"}}),
        json.dumps({"type": "turn.completed"}),
    ])
    out = parse_command_output(stream, output_format="jsonl")
    assert out["text"] == "最终答案"
    assert out["raw"]["event_count"] == 4


def test_command_agent_prompt_arg_placeholder(server):
    script = (
        "import json, sys\n"
        "prompt = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "print(json.dumps({'text': 'prompt_arg|' + prompt}))\n"
    )
    agent = CommandAgent(
        server.url, "hermes-1", [{"name": "analyst", "actions": ["brief"]}],
        [sys.executable, "-c", script, "{prompt}"], token=TOKEN,
        output_format="json", poll_wait=1)
    agent.start()
    try:
        task = HubClient(server.url, token=TOKEN).submit(
            "analyst", "brief", {"topic": "债券"}, wait=True, timeout_s=8)
        assert task["state"] == "succeeded"
        assert task["result"]["text"].startswith("prompt_arg|")
        assert "债券" in task["result"]["text"]
    finally:
        agent.stop()


def test_dsh_command_agent_end_to_end(server):
    from multi_agent.external import DSHCommandAgent

    class FakeRunner:
        def __init__(self):
            self.calls = []

        def run(self, agent, prompt, **kwargs):
            self.calls.append((agent, prompt, kwargs))
            if "失败" in prompt:
                return {"ok": False, "subagent": agent, "error": "turn_failed",
                        "detail": {"kind": "failed"}}
            return {"ok": True, "subagent": agent, "output": {"verdict": "pass"},
                    "session_id": "sess-1", "duration_ms": 5}

    runner = FakeRunner()
    agent = DSHCommandAgent(
        server.url, "dsh-1", [{"name": "reviewer", "actions": ["review"]}],
        token=TOKEN, runner=runner, poll_wait=1)
    agent.start()
    try:
        client = HubClient(server.url, token=TOKEN)
        task = client.submit("reviewer", "review", {"pr": 7}, wait=True, timeout_s=8)
        assert task["state"] == "succeeded"
        assert task["result"]["data"] == {"verdict": "pass"}
        assert task["result"]["session_id"] == "sess-1"
        assert runner.calls and runner.calls[0][0] == "dsh-1"
        assert "reviewer" in runner.calls[0][1]

        bad = client.submit("reviewer", "review", {"note": "失败"}, wait=True, timeout_s=8)
        assert bad["state"] == "failed"
        assert "DSH 执行失败" in json.dumps(bad.get("error"), ensure_ascii=False)
    finally:
        agent.stop()


def test_cli_attach_preset_codex_and_custom_validation(monkeypatch, capsys):
    captured = {}

    class FakeCommandAgent:
        def __init__(self, hub, agent_id, roles, command, **kwargs):
            captured.update({"command": command, **kwargs})
            self.command = [command] if isinstance(command, str) else list(command)
            self.runtime = types.SimpleNamespace(
                manifest=lambda: [{"name": "r", "actions": ["a"]}])

        def start(self):
            return {"agent_id": "c1"}

        def stop(self):
            pass

    monkeypatch.setattr("multi_agent.external.CommandAgent", FakeCommandAgent)
    monkeypatch.setattr("multi_agent.cli.time.sleep",
                        lambda _s: (_ for _ in ()).throw(KeyboardInterrupt()))
    rc = cli_main(["attach", "--hub", "http://127.0.0.1:9", "--id", "c1",
                   "--role", "r:a", "--preset", "codex"])
    assert rc == 0
    assert captured["command"] == "codex exec --json -"
    assert captured["output_format"] == "jsonl"

    # 自定义预设没给 --command 直接报错
    rc = cli_main(["attach", "--hub", "http://127.0.0.1:9", "--id", "c1",
                   "--role", "r:a", "--preset", "custom"])
    assert rc == 2
    assert "需要 --command" in capsys.readouterr().err


def test_teams_attach_commands_all_runtimes_and_panel_preset(tmp_path, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_TOKEN", raising=False)
    prof = load_profile(str(PROFILES / "meeting.yaml"))
    agent = prof.agents["meeting-analysis"]
    for pid in ("claude", "codex", "openclaw", "hermes", "dsh"):
        cmd = build_attach_command(prof, agent, "http://hub.local:8787", preset=pid)
        assert "multi-agent attach" in cmd and f"--preset {pid}" in cmd
    codex = build_attach_command(prof, agent, "http://hub.local:8787", preset="codex")
    assert "codex exec --json -" in codex
    lobster = build_attach_command(prof, agent, "http://hub.local:8787", preset="openclaw")
    assert "openclaw agent --message" in lobster and "{prompt}" in lobster
    dsh = build_attach_command(prof, agent, "http://hub.local:8787", preset="dsh")
    assert "--dsh-profile sdk" in dsh and "--command" not in dsh
    with pytest.raises(ValueError):
        build_attach_command(prof, agent, "", preset="custom", command="")

    state_path = tmp_path / "state.json"
    hub = FakeHub()
    hub.url = "http://hub.local:8787"
    st = PanelState(str(PROFILES / "debate_stock.yaml"),
                    state_path=str(state_path), hub=hub)
    teams = st.teams()
    debate = next(t for t in teams if t["id"] == "debate_stock")
    assert {"claude", "codex", "openclaw", "hermes", "dsh"} <= set(
        debate["attach_presets"][i]["id"] for i in range(len(debate["attach_presets"])))
    a = next(x for x in debate["agents"] if x["id"] == "research-a")
    assert set(a["attach_commands"]) >= {"claude", "codex", "openclaw", "hermes", "dsh"}
    assert a["attach_preset"] == "claude"

    # 切到 Codex 并保存
    res = st.set_agent_attach("debate_stock", "research-a", preset="codex")
    assert res["ok"] is True and res["agent"]["attach_preset"] == "codex"
    assert "codex exec --json -" in res["attach_command"]
    # 自定义命令 + 拒绝明文 token
    bad = st.set_agent_attach("debate_stock", "research-a", preset="custom",
                              command="my-agent run --token abc")
    assert bad["ok"] is False and bad["code"] == "bad_request"
    custom = st.set_agent_attach("debate_stock", "research-a", preset="custom",
                                 command="my-agent run --json {prompt}")
    assert custom["ok"] is True
    assert "--preset custom" in custom["attach_command"]
    assert "my-agent run --json {prompt}" in custom["attach_command"]
    assert st.set_agent_attach("debate_stock", "ghost", preset="codex")["code"] == "agent_missing"
    assert st.set_agent_attach("nope", "research-a", preset="codex")["code"] == "team_missing"
    # 重启后保留选择
    st2 = PanelState(str(PROFILES / "debate_stock.yaml"),
                     state_path=str(state_path), hub=FakeHub())
    a2 = next(x for t in st2.teams() if t["id"] == "debate_stock"
              for x in t["agents"] if x["id"] == "research-a")
    assert a2["attach_preset"] == "custom"
    assert "my-agent run --json {prompt}" in a2["attach_command"]


def test_panel_http_teams_preset_route(tmp_path):
    srv = PanelServer(profile_path=str(PROFILES / "meeting.yaml"),
                      state_path=str(tmp_path / "s.json"),
                      host="127.0.0.1", port=0, require_token=False)
    srv.start_background()
    try:
        code, data = _http(srv.url + "/api/teams")
        assert code == 200
        assert any(p["id"] == "codex" for p in data["teams"][0]["attach_presets"])
        code, data = _http(srv.url + "/api/teams/preset", "POST",
                           {"team_id": "meeting", "agent_id": "meeting-analysis",
                            "preset": "dsh"})
        assert code == 200 and data["ok"] is True
        assert data["agent"]["attach_preset"] == "dsh"
        assert "--preset dsh" in data["attach_command"]
        code, data = _http(srv.url + "/api/teams/preset", "POST",
                           {"team_id": "meeting", "agent_id": "meeting-analysis",
                            "preset": "unknown"})
        assert code == 400 and data["code"] == "bad_request"
        code, data = _http(srv.url + "/api/teams/preset", "POST",
                           {"team_id": "meeting", "agent_id": "ghost",
                            "preset": "codex"})
        assert code == 404 and data["code"] == "agent_missing"
    finally:
        srv.stop()


def test_revoke_stops_agent_and_reclaim_rebinds(server):
    agent = CommandAgent(
        server.url, "cc-revoke", [{"name": "r", "actions": ["a"]}],
        [sys.executable, "-c", "print('ok')"], token=TOKEN, poll_wait=1)
    agent.start()
    try:
        client = HubClient(server.url, token=TOKEN)
        assert any(a["agent_id"] == "cc-revoke" for a in client.agents()["agents"])
        result = server.hub.revoke_agent("cc-revoke")
        assert result["agent_id"] == "cc-revoke"
        deadline = time.time() + 5
        while time.time() < deadline and not agent.runtime.stopped:
            time.sleep(0.05)
        assert agent.runtime.stopped is True
        assert all(a["agent_id"] != "cc-revoke" for a in client.agents()["agents"])
        with pytest.raises(HubError) as err:
            client.register("cc-revoke", [{"name": "r", "actions": ["a"]}])
        assert err.value.code == "agent_removed"
        # 重新跑 attach：显式 reclaim 才能重新绑定同一 id
        client.register("cc-revoke", [{"name": "r", "actions": ["a"]}],
                        reclaim=True)
        assert any(a["agent_id"] == "cc-revoke" for a in client.agents()["agents"])
    finally:
        agent.stop()


def test_panel_remove_agent_revokes_hub_agent(tmp_path, server):
    agent = CommandAgent(
        server.url, "cc-rm", [{"name": "r", "actions": ["a"]}],
        [sys.executable, "-c", "print('ok')"], token=TOKEN, poll_wait=1)
    agent.start()
    try:
        src = tmp_path / "p.yaml"
        src.write_text("profile: t\nmodels: {}\nagents: []\nroles: []\n",
                       encoding="utf-8")
        st = PanelState(str(src), state_path=str(tmp_path / "s.json"),
                        hub=HubProbe(server.url, token=TOKEN))
        res = st.remove_agent("cc-rm")
        assert res["ok"] is True and res["hub"]["agent_id"] == "cc-rm"
        assert all(a["agent_id"] != "cc-rm"
                   for a in HubClient(server.url, token=TOKEN).agents()["agents"])
        assert st.snapshot()["live_agents"] == []
    finally:
        agent.stop()
