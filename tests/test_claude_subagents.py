"""Claude Code subagent 适配单测：定义生成、CLI runner、lead 扇出、本地 exec。"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from multi_agent.integrations import claude_subagents as cs

FAKE_CLAUDE = r'''
import json
import os
import sys
import time

args = sys.argv[1:]
prompt = sys.stdin.read()
agent = None
agents = None
for i, item in enumerate(args):
    if item == "--agent" and i + 1 < len(args):
        agent = args[i + 1]
    if item == "--agents" and i + 1 < len(args):
        agents = json.loads(args[i + 1])
record = os.environ.get("FAKE_CLAUDE_RECORD")
if record:
    with open(record, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": args, "agent": agent, "agents": agents,
                             "prompt": prompt,
                             "pythonpath": os.environ.get("PYTHONPATH", "")},
                            ensure_ascii=False) + "\n")
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "sleep":
    time.sleep(5)
if mode == "bad_output":
    print("not json at all")
    sys.exit(0)
if mode == "is_error":
    print(json.dumps({"type": "result", "is_error": True, "result": "boom"}))
    sys.exit(0)
if mode == "nonzero":
    print(json.dumps({"type": "result", "is_error": False, "result": "oops"}))
    sys.exit(3)
if mode == "invalid_json":
    print(json.dumps({"type": "result", "is_error": False,
                      "result": "plain text answer"}))
    sys.exit(0)
if mode == "fenced":
    print(json.dumps({"type": "result", "is_error": False,
                      "result": "```json\n{\"ok\": true, \"n\": 1}\n```"}))
    sys.exit(0)
if mode == "structured":
    print(json.dumps({"type": "result", "is_error": False, "result": "ignored",
                      "structured_output": {"ok": True, "from": "structured"}}))
    sys.exit(0)
if mode == "inner_fail":
    print(json.dumps({"type": "result", "is_error": False,
                      "result": json.dumps({"ok": False, "error": "inner_fail"})}))
    sys.exit(0)
marker = "## 当前任务\n"
if marker in prompt:
    body = prompt.split(marker, 1)[1].lstrip()
    task, _ = json.JSONDecoder().raw_decode(body)
    out = {"ok": True, "agent": agent, "task": task, "has_def": bool(agents)}
else:
    out = {"ok": True, "echo": prompt, "agent": agent, "has_def": bool(agents)}
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False,
    "result": json.dumps(out, ensure_ascii=False),
    "session_id": "s-1", "num_turns": 1, "total_cost_usd": 0.01,
}, ensure_ascii=False))
'''


def _fake_claude(tmp_path: Path) -> Path:
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE, encoding="utf-8")
    return script


class FakeRunner:
    """记录调用与并发度；解析 bridge 传入的任务 JSON。"""

    def __init__(self, *, delay: float = 0.0, envelope_fail=(),
                 output_fail=(), raise_agents=()):
        self.delay = delay
        self.envelope_fail = set(envelope_fail)
        self.output_fail = set(output_fail)
        self.raise_agents = set(raise_agents)
        self.calls = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def reset_stats(self):
        with self._lock:
            self.calls = []
            self.active = 0
            self.max_active = 0

    def run(self, agent, prompt, definition=None):
        marker = "## 当前任务\n"
        body = prompt.split(marker, 1)[1].lstrip()
        task, _ = json.JSONDecoder().raw_decode(body)
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append((agent, task, definition.name if definition else None))
        try:
            if self.delay:
                time.sleep(self.delay)
            if agent in self.raise_agents:
                raise RuntimeError("runner exploded")
            if agent in self.envelope_fail:
                return {"ok": False, "error": "runner_failed"}
            if agent in self.output_fail:
                return {"ok": True, "output": {"ok": False, "error": "cap_failed"}}
            return {"ok": True, "output": {
                "ok": True, "agent": agent, "task": task,
                "definition": definition.name if definition else None}}
        finally:
            with self._lock:
                self.active -= 1


class DummyRuntime:
    def __init__(self):
        self.handlers = {}

    def add_handler(self, capability, action, fn):
        self.handlers[(capability, action)] = fn


# ---------------------------------------------------------------- definitions


def test_definitions_from_roles_and_markdown_roundtrip(tmp_path):
    roles = [
        {"name": "reviewer", "actions": ["plan", "merge"],
         "description": "评审员"},
        {"name": "tester", "actions": ["run"], "description": "测试"},
    ]
    defs = cs.definitions_from_roles(
        roles, tools="Read, Bash", model="sonnet",
        prompt_suffixes={"reviewer": "额外要求"},
        model_by_capability={"tester": "haiku"})
    by_cap = {d.capabilities[0]: d for d in defs}
    assert by_cap["reviewer"].name == "reviewer"
    assert by_cap["reviewer"].tools == ("Read", "Bash")
    assert by_cap["reviewer"].model == "sonnet"
    assert "额外要求" in by_cap["reviewer"].prompt
    assert by_cap["tester"].model == "haiku"
    md = by_cap["reviewer"].to_markdown()
    assert md.startswith("---\nname: reviewer\ndescription: ")
    assert "tools: Read, Bash" in md
    assert "model: sonnet" in md
    assert "额外要求" in md

    out = tmp_path / "agents"
    res = cs.write_agent_files(defs, out)
    assert res["ok"] and len(res["written"]) == 2 and not res["unchanged"]
    assert (out / "reviewer.md").read_text(encoding="utf-8") == md
    again = cs.write_agent_files(defs, out)
    assert not again["written"] and len(again["unchanged"]) == 2

    # 已有文件被改过：默认冲突整体失败，不写其他新文件
    (out / "reviewer.md").write_text("changed", encoding="utf-8")
    extra = cs.SubagentDefinition(name="extra", description="d", prompt="p")
    with pytest.raises(FileExistsError):
        cs.write_agent_files([*defs, extra], out)
    assert not (out / "extra.md").exists()
    assert (out / "reviewer.md").read_text(encoding="utf-8") == "changed"

    fixed = cs.write_agent_files([*defs, extra], out, overwrite=True)
    assert "reviewer.md" in " ".join(fixed["written"])
    assert (out / "reviewer.md").read_text(encoding="utf-8") == md
    assert (out / "extra.md").exists()


def test_definition_validation_and_name_collisions():
    with pytest.raises(ValueError):
        cs.SubagentDefinition(name="../evil", description="d", prompt="p")
    with pytest.raises(ValueError):
        cs.SubagentDefinition(name="Upper", description="d", prompt="p")
    with pytest.raises(ValueError):
        cs.SubagentDefinition(name="ok", description="", prompt="p")
    with pytest.raises(ValueError):
        cs.SubagentDefinition(name="ok", description="d", prompt="p", tools=["A\nB"])
    with pytest.raises(ValueError):
        cs.SubagentDefinition(name="ok", description="d", prompt="p", model="sonnet\n---")
    with pytest.raises(ValueError):
        cs.definitions_from_roles([
            {"name": "a", "actions": ["x"]},
            {"name": "b", "actions": ["x"]},
        ], name_map={"a": "same", "b": "same"})
    with pytest.raises(ValueError):
        cs.definitions_from_roles([{"name": "a", "actions": []}])
    with pytest.raises(ValueError):
        cs.definitions_from_roles([])
    # 名字冲突/中文 capability 自动 slug
    defs = cs.definitions_from_roles([{"name": "Code Reviewer", "actions": ["x"]}])
    assert defs[0].name == "code-reviewer"
    assert defs[0].cli_dict() == code_dict(defs[0])


def code_dict(defn):
    return {"description": defn.description, "prompt": defn.prompt}


def test_code_review_definitions_are_cli_ready():
    defs = cs.code_review_definitions()
    assert [d.name for d in defs] == ["code-reviewer", "code-tester"]
    by_name = {d.name: d for d in defs}
    assert by_name["code-reviewer"].capabilities == ("reviewer",)
    assert by_name["code-reviewer"].actions == ("plan", "review_group", "merge", "review")
    assert by_name["code-tester"].capabilities == ("tester",)
    assert "claude_subagents exec --capability reviewer" in by_name["code-reviewer"].prompt
    assert "claude_subagents exec --capability tester" in by_name["code-tester"].prompt
    assert "不联网" in by_name["code-reviewer"].prompt
    agents = cs.cli_agents_json(defs)
    assert set(agents) == {"code-reviewer", "code-tester"}
    assert set(agents["code-reviewer"]) == {"description", "prompt", "tools"}


# --------------------------------------------------------------------- runner


def _runner(tmp_path, defs, script, mode="ok", **kw):
    record = tmp_path / f"record-{mode}-{len(list(tmp_path.glob('record-*')))}.jsonl"
    runner = cs.ClaudeSubagentRunner(
        defs, command=[sys.executable, str(script)], cwd=str(tmp_path),
        env={"FAKE_CLAUDE_RECORD": str(record), "FAKE_CLAUDE_MODE": mode},
        allowed_tools=["Read", "Bash"], permission_mode="plan", **kw)
    return runner, record


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_runner_command_json_and_no_shell(tmp_path):
    script = _fake_claude(tmp_path)
    defs = cs.code_review_definitions()
    runner, record = _runner(tmp_path, defs, script)
    out = runner.run("code-reviewer", "hello runner")
    assert out["ok"] is True
    assert out["output"]["echo"] == "hello runner"
    assert out["subagent"] == "code-reviewer"
    assert out["session_id"] == "s-1" and out["num_turns"] == 1
    assert out["duration_ms"] >= 0
    recs = _records(record)
    assert len(recs) == 1
    rec = recs[0]
    argv = rec["argv"]
    assert "-p" in argv and "--output-format" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert "--no-session-persistence" in argv
    assert argv[argv.index("--agent") + 1] == "code-reviewer"
    assert rec["prompt"] == "hello runner"
    repo_root = str(Path(cs.__file__).resolve().parents[2])
    assert repo_root in rec["pythonpath"].split(os.pathsep)
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--permission-mode") + 1] == "plan"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Bash"
    assert argv[argv.index("--cwd") + 1] if "--cwd" in argv else True  # cwd 走 subprocess
    assert set(rec["agents"]) == {"code-reviewer"}
    assert rec["agents"]["code-reviewer"]["tools"] == ["Read", "Grep", "Glob", "Bash"]

    # 内置 subagent 可不带定义：不传 --agents
    runner2 = cs.ClaudeSubagentRunner(
        [], command=[sys.executable, str(script)], cwd=str(tmp_path),
        env={"FAKE_CLAUDE_RECORD": str(record)})
    out2 = runner2.run("Explore", "find files")
    assert out2["ok"] is True and out2["output"]["agent"] == "Explore"
    assert _records(record)[-1]["agents"] is None


def test_runner_modes_and_errors(tmp_path):
    script = _fake_claude(tmp_path)

    def run_mode(mode, **kw):
        runner, _ = _runner(tmp_path, [], script, mode=mode, **kw)
        return runner.run("Explore", "prompt", timeout_s=kw.pop("timeout_s", None)
                          if "timeout_s" in kw else 1.0)

    out = run_mode("structured")
    assert out["ok"] is True and out["output"] == {"ok": True, "from": "structured"}

    out = run_mode("fenced")
    assert out["ok"] is True and out["output"] == {"ok": True, "n": 1}

    out = run_mode("inner_fail")
    assert out["ok"] is True and out["output"] == {"ok": False, "error": "inner_fail"}

    out = run_mode("invalid_json")
    assert out["ok"] is False and out["error"] == "invalid_json"
    runner, _ = _runner(tmp_path, [], script, mode="invalid_json", strict_json=False)
    out = runner.run("Explore", "prompt")
    assert out["ok"] is True and out["output"] == "plain text answer"

    out = run_mode("is_error")
    assert out["ok"] is False and out["error"] == "subagent_error"
    out = run_mode("nonzero")
    assert out["ok"] is False and out["error"] == "nonzero_exit"
    out = run_mode("bad_output")
    assert out["ok"] is False and out["error"] == "bad_output"

    out = run_mode("sleep", timeout_s=0.2)
    assert out["ok"] is False and out["error"] == "timeout"

    missing = cs.ClaudeSubagentRunner([], command="/no/such/claude-binary")
    out = missing.run("Explore", "prompt")
    assert out["ok"] is False and out["error"] == "claude_not_found"

    out = runner.run("Explore", "   ")
    assert out["ok"] is False and out["error"] == "empty_prompt"


def test_runner_build_command_options(tmp_path):
    defn = cs.SubagentDefinition(
        name="worker", description="d", prompt="p", tools=["Read"],
        output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}})
    runner = cs.ClaudeSubagentRunner(
        [defn], command="claude",
        model="sonnet", allowed_tools=["Read", "Grep"], disallowed_tools=["Bash"],
        permission_mode="acceptEdits", permission_prompts="host",
        mcp_config={"mcpServers": {}}, strict_mcp_config=True,
        add_dirs=["/tmp/a", "/tmp/b"], max_budget_usd=0.5,
        extra_args=["--verbose"])
    cmd = runner.build_command("worker")
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "sonnet"
    assert cmd[cmd.index("--allowedTools") + 1] == "Read,Grep"
    assert cmd[cmd.index("--disallowedTools") + 1] == "Bash"
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert cmd[cmd.index("--permission-prompts") + 1] == "host"
    assert "--strict-mcp-config" in cmd
    assert cmd.count("--add-dir") == 1 and "/tmp/a" in cmd and "/tmp/b" in cmd
    assert cmd[cmd.index("--max-budget-usd") + 1] == "0.5"
    assert "--verbose" in cmd
    assert "--json-schema" in cmd
    with pytest.raises(ValueError):
        runner.build_command(
            "worker", definition=cs.SubagentDefinition(
                name="other", description="d", prompt="p"))
    with pytest.raises(ValueError):
        cs.ClaudeSubagentRunner([], permission_mode="bogus")
    with pytest.raises(ValueError):
        cs.ClaudeSubagentRunner([], permission_prompts="bogus")


# ---------------------------------------------------------------------- bridge


def _bridge_roles():
    return [
        {"name": "reviewer", "actions": ["plan", "review_group", "merge"], "description": "审"},
        {"name": "tester", "actions": ["run"], "description": "测"},
    ]


def test_bridge_manifests_register_and_direct_call():
    runner = FakeRunner()
    bridge = cs.SubagentBridge(
        _bridge_roles(), runner=runner,
        lead={"name": "review-lead", "capabilities": ["reviewer", "tester"]})
    manifests = {m["name"]: m for m in bridge.manifests()}
    assert set(manifests) == {"reviewer", "tester", "review-lead"}
    assert manifests["review-lead"]["actions"] == ["delegate"]

    runtime = DummyRuntime()
    assert bridge.register(runtime) is runtime
    assert set(runtime.handlers) == {
        ("reviewer", "plan"), ("reviewer", "review_group"), ("reviewer", "merge"),
        ("tester", "run"), ("review-lead", "delegate"),
    }
    # 直接挂到 Hub 的能力返回子代理原始结果对象（不包一层，兼容流水线字段）
    out = runtime.handlers[("reviewer", "plan")](
        {"repo_root": "/tmp/repo"}, {"task_id": "t1", "agent_id": "a1", "extra": 1})
    assert out["ok"] is True and out["agent"] == "reviewer"
    assert out["task"]["params"] == {"repo_root": "/tmp/repo"}
    assert out["task"]["context"] == {"agent_id": "a1", "task_id": "t1"}
    agent, task, defn_name = runner.calls[0]
    assert (agent, defn_name) == ("reviewer", "reviewer")

    # 子代理输出里 ok=False 也要变成失败
    bridge_out = cs.SubagentBridge(_bridge_roles(),
                                   runner=FakeRunner(output_fail={"reviewer"}))
    res = bridge_out.handlers()["reviewer"]["plan"]({}, {})
    assert res["ok"] is False and res["error"] == "cap_failed"
    assert res["subagent"] == "reviewer" and res["capability"] == "reviewer"

    # runner 抛异常/返回失败结构
    bridge_raise = cs.SubagentBridge(_bridge_roles(),
                                     runner=FakeRunner(raise_agents={"reviewer"}))
    res = bridge_raise.handlers()["reviewer"]["plan"]({}, {})
    assert res["ok"] is False and res["error"] == "runner_error"
    assert "RuntimeError" in res["detail"]

    bridge_env = cs.SubagentBridge(_bridge_roles(),
                                   runner=FakeRunner(envelope_fail={"tester"}))
    res = bridge_env.handlers()["tester"]["run"]({}, {})
    assert res["ok"] is False and res["error"] == "runner_failed"


def test_bridge_lead_delegate_fanout_parallel_and_order():
    runner = FakeRunner(delay=0.12)
    bridge = cs.SubagentBridge(
        _bridge_roles(), runner=runner, max_workers=3,
        lead={"name": "review-lead", "capabilities": ["reviewer", "tester"]})
    params = {"tasks": [
        {"capability": "reviewer", "action": "plan", "params": {"repo_root": "/r"}},
        {"capability": "tester", "action": "run", "params": {"repo_root": "/r"}},
        {"capability": "reviewer", "action": "review_group",
         "params": {"group_id": "g1"}},
    ]}
    out = bridge.handlers()["review-lead"]["delegate"](params, {"task_id": "lead-1"})
    assert out["ok"] is True
    assert out["lead"] == "review-lead"
    assert out["count"] == 3 and out["succeeded"] == 3 and out["failed"] == 0
    assert out["failed_indexes"] == [] and out["max_workers"] == 3
    assert out["subagents"] == ["reviewer", "tester"]
    assert [r["index"] for r in out["results"]] == [0, 1, 2]
    assert [r["capability"] for r in out["results"]] == ["reviewer", "tester", "reviewer"]
    assert [r["subagent"] for r in out["results"]] == ["reviewer", "tester", "reviewer"]
    assert [r["output"]["task"]["params"] for r in out["results"]] == [
        {"repo_root": "/r"}, {"repo_root": "/r"}, {"group_id": "g1"}]
    assert all(r["output"]["task"]["context"] == {"task_id": "lead-1"}
               for r in out["results"])
    # 真并发，且每个任务都在自己的 subagent 上跑
    assert runner.max_active >= 2
    assert [c[0] for c in runner.calls].count("reviewer") == 2
    assert [c[0] for c in runner.calls].count("tester") == 1

    # max_workers 可按请求降为串行
    runner.reset_stats()
    out2 = bridge.handlers()["review-lead"]["delegate"](
        {"tasks": params["tasks"], "max_workers": 1}, {})
    assert out2["ok"] is True and out2["max_workers"] == 1
    assert runner.max_active == 1


def test_bridge_delegate_aggregates_failures_and_requires_lead():
    runner = FakeRunner(envelope_fail={"tester"}, raise_agents=set(),
                        output_fail={"reviewer"})
    # 给 reviewer 的 output_fail 会让第一条失败，tester 的 envelope 失败，第三条 ok
    roles = _bridge_roles()
    bridge = cs.SubagentBridge(
        roles, runner=runner,
        lead={"name": "lead", "capabilities": ["reviewer", "tester"]})
    out = bridge.handlers()["lead"]["delegate"]({"tasks": [
        {"capability": "reviewer", "action": "plan", "params": {}},
        {"capability": "tester", "action": "run", "params": {}},
        {"capability": "reviewer", "action": "merge", "params": {}},
    ]}, {})
    # reviewer 的 action 都会走 output_fail -> 前两条失败？第三条也失败；tester 失败
    assert out["ok"] is False and out["failed"] == 3
    assert out["failed_indexes"] == [0, 1, 2]
    assert out["results"][0]["error"] == "cap_failed"
    assert out["results"][1]["error"] == "runner_failed"
    assert all("index" in r for r in out["results"])

    # 部分成功：只让 tester 失败
    runner2 = FakeRunner(envelope_fail={"tester"})
    bridge2 = cs.SubagentBridge(
        roles, runner=runner2, lead={"name": "lead", "capabilities": ["reviewer", "tester"]})
    out2 = bridge2.handlers()["lead"]["delegate"]({"tasks": [
        {"capability": "reviewer", "action": "plan", "params": {}},
        {"capability": "tester", "action": "run", "params": {}},
        {"capability": "reviewer", "action": "merge", "params": {}},
    ]}, {})
    assert out2["ok"] is False and out2["succeeded"] == 2 and out2["failed"] == 1
    assert out2["failed_indexes"] == [1]
    assert out2["results"][0]["ok"] is True and out2["results"][2]["ok"] is True
    assert out2["results"][1]["error"] == "runner_failed"

    # 没配 lead 时 delegate 不可用
    no_lead = cs.SubagentBridge(roles, runner=FakeRunner())
    assert "delegate" not in no_lead.handlers().get("reviewer", {})
    assert no_lead.manifests()[-1]["name"] == "tester"
    with pytest.raises(ValueError):
        cs.SubagentBridge(roles, runner=FakeRunner(), lead={"name": "reviewer"})


def test_bridge_delegate_validation_errors_do_not_call_runner():
    runner = FakeRunner()
    bridge = cs.SubagentBridge(
        _bridge_roles(), runner=runner, max_workers=2, max_tasks=4,
        lead={"name": "lead", "capabilities": ["tester"]})
    delegate = bridge.handlers()["lead"]["delegate"]

    assert delegate([], {} )["error"] == "bad_params"
    assert delegate({}, {})["error"] == "empty_tasks"
    assert delegate({"tasks": "x"}, {})["error"] == "empty_tasks"
    small = cs.SubagentBridge(
        _bridge_roles(), runner=runner, max_tasks=2,
        lead={"name": "lead", "capabilities": ["tester"]})
    assert small.delegate({"tasks": [{}] * 3})["error"] == "too_many_tasks"
    assert delegate({"tasks": [{"capability": "tester", "action": "run"}],
                     "max_workers": 0}, {})["error"] == "bad_max_workers"
    assert delegate({"tasks": [{"capability": "tester", "action": "run"}],
                     "max_workers": True}, {})["error"] == "bad_max_workers"

    out = delegate({"tasks": [
        "bad-task",
        {},
        {"capability": "reviewer", "action": "plan"},
    ]}, {})
    assert out["ok"] is False and out["count"] == 3 and out["failed"] == 3
    assert [r["error"] for r in out["results"]] == [
        "invalid_task", "missing_capability", "capability_not_allowed"]

    # capability 允许但 action/params 不合法
    out = delegate({"tasks": [
        {"capability": "tester", "action": "nope"},
        {"capability": "tester", "action": "run", "params": []},
    ]}, {})
    assert [r["error"] for r in out["results"]] == ["unknown_action", "bad_params"]
    assert runner.calls == []

    # 没配 lead 的 bridge 直接调 delegate
    no_lead = cs.SubagentBridge(_bridge_roles(), runner=runner)
    assert no_lead.delegate({"tasks": [{}]})["error"] == "no_lead_role"

    # 超大 prompt 提前拒绝
    big = cs.SubagentBridge(_bridge_roles(), runner=FakeRunner(), max_prompt_chars=1000)
    res = big.handlers()["reviewer"]["plan"]({"blob": "x" * 4000}, {})
    assert res["ok"] is False and res["error"] == "prompt_too_large"


def test_bridge_unknown_capability_and_direct_params_validation():
    runner = FakeRunner()
    bridge = cs.SubagentBridge(_bridge_roles(), runner=runner)
    h = bridge._direct_handler("reviewer", "plan")
    assert h([], {})["ok"] is False and h([], {})["error"] == "bad_params"
    # 角色表没有的能力/动作
    assert "unknown" not in bridge.handlers()
    bad = cs.SubagentBridge(
        [{"name": "reviewer", "actions": ["plan"]}], runner=runner,
        definitions=[cs.SubagentDefinition(
            name="reviewer", description="d", prompt="p", capabilities=("reviewer",))])
    assert bad._invoke("nope", "plan", {})["error"] == "unknown_capability"
    assert bad._invoke("reviewer", "nope", {})["error"] == "unknown_action"


def test_bridge_with_real_runner_fake_claude_script(tmp_path):
    script = _fake_claude(tmp_path)
    record = tmp_path / "bridge-record.jsonl"
    defs = cs.code_review_definitions()
    roles = [
        {"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"]},
        {"name": "tester", "actions": ["run"]},
    ]
    runner = cs.ClaudeSubagentRunner(
        defs, command=[sys.executable, str(script)], cwd=str(tmp_path),
        env={"FAKE_CLAUDE_RECORD": str(record)})
    bridge = cs.SubagentBridge(
        roles, definitions=defs, runner=runner,
        lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]})
    out = bridge.handlers()["code-lead"]["delegate"]({"tasks": [
        {"capability": "reviewer", "action": "plan", "params": {"repo_root": str(tmp_path)}},
        {"capability": "tester", "action": "run",
         "params": {"repo_root": str(tmp_path), "cmd": [sys.executable, "-c", "print('1 passed')"]}},
    ]}, {})
    assert out["ok"] is True and out["failed"] == 0
    assert [r["subagent"] for r in out["results"]] == ["code-reviewer", "code-tester"]
    assert out["results"][0]["output"]["task"]["capability"] == "reviewer"
    assert out["results"][1]["output"]["agent"] == "code-tester"
    recs = _records(record)
    assert len(recs) == 2
    by_agent = {r["agent"]: r for r in recs}
    assert set(by_agent) == {"code-reviewer", "code-tester"}
    assert set(by_agent["code-reviewer"]["agents"]) == {"code-reviewer"}
    assert "--no-session-persistence" in by_agent["code-reviewer"]["argv"]
    assert "--dangerously-skip-permissions" not in by_agent["code-reviewer"]["argv"]


# ------------------------------------------------------------- local exec/CLI


def test_local_action_tester_and_reviewer_dispatch(tmp_path):
    out = cs.local_action("tester", "run", {
        "repo_root": str(tmp_path),
        "cmd": [sys.executable, "-c", "print('1 passed in 0.01s')"],
    })
    assert out["ok"] is True and out["passed"] == 1
    bad = cs.local_action("tester", "run", {})
    assert bad["ok"] is False and bad["error"] == "no_repo_root"
    assert cs.local_action("tester", "nope", {})["error"] == "unknown_action"
    assert cs.local_action("reviewer", "nope", {})["error"] == "unknown_action"
    # reviewer/plan 走 code_review 的参数校验（不炸）
    res = cs.local_action("reviewer", "plan", {})
    assert isinstance(res, dict) and res.get("ok") is False
    unknown = cs.local_action("other", "x", {})
    assert unknown["ok"] is False and unknown["error"] == "unknown_local_capability"


def test_exec_cli_inline_and_stdin(tmp_path, monkeypatch, capsys):
    rc = cs._main(["exec", "--capability", "tester", "--action", "run",
                   "--params", json.dumps({
                       "repo_root": str(tmp_path),
                       "cmd": [sys.executable, "-c", "print('2 passed')"]})])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["passed"] == 2

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "repo_root": str(tmp_path),
        "cmd": [sys.executable, "-c", "print('0 passed')"]})))
    rc = cs._main(["exec", "--capability", "tester", "--action", "run",
                   "--params-file", "-", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    rc = cs._main(["exec", "--capability", "unknown", "--action", "x"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"] == "unknown_local_capability"

    rc = cs._main(["exec", "--capability", "tester", "--action", "run",
                   "--params", "not-json"])
    assert rc == 2
    assert json.loads(capsys.readouterr().out)["error"] == "bad_params"


def test_install_cli_and_main_cli_subcommand(tmp_path, capsys):
    out_dir = tmp_path / "agents"
    rc = cs._main(["install", "--preset", "code-review", "--out", str(out_dir),
                   "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] and len(payload["written"]) == 2
    assert (out_dir / "code-reviewer.md").exists()
    assert (out_dir / "code-tester.md").exists()
    # 再装一遍无需覆盖；内容一致
    rc = cs._main(["install", "--preset", "code-review", "--out", str(out_dir)])
    assert rc == 0
    assert "写入 0 个" in capsys.readouterr().out
    # --print 不落盘
    rc = cs._main(["install", "--preset", "code-review", "--print"])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert [d["name"] for d in printed] == ["code-reviewer", "code-tester"]

    rc = cs._main(["install", "--preset", "code-review", "--capability", "tester",
                   "--out", str(tmp_path / "only-tester")])
    assert rc == 0
    assert (tmp_path / "only-tester" / "code-tester.md").exists()
    assert not (tmp_path / "only-tester" / "code-reviewer.md").exists()

    # 未知项目/参数错误
    assert cs._main(["install", "--project", "nope"]) == 2
    assert cs._main(["install"]) == 2
    capsys.readouterr()

    # 主 CLI 入口转发
    from multi_agent.cli import main as cli_main
    out2 = tmp_path / "main-cli-agents"
    rc = cli_main(["claude-agents", "--preset", "code-review", "--out", str(out2),
                   "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] and len(payload["written"]) == 2


def test_install_project_roles_build_definitions():
    defs = cs.build_definitions_cli(project="game-server",
                                    capabilities=["reviewer", "tester"])
    assert {d.name for d in defs} == {"reviewer", "tester"}
    assert set(defs[0].actions) | set(defs[1].actions) == {
        "plan", "review_group", "merge", "review", "run",
        "run_shard", "report", "policy"}
    tester = next(d for d in defs if d.capabilities == ("tester",))
    assert {"run", "plan", "run_shard", "report", "policy"} <= set(tester.actions)
    with pytest.raises(ValueError):
        cs.build_definitions_cli(project="game-server", capabilities=["nope"])
    with pytest.raises(ValueError):
        cs.build_definitions_cli(preset="code-review", project="game-server")


def test_local_action_tester_supports_release_gate_actions(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    plan = cs.local_action("tester", "plan", {
        "repo_root": str(repo), "stage": "release"})
    assert plan["ok"] is True and len(plan["shards"]) == 1
    shard = cs.local_action("tester", "run_shard", {
        "repo_root": str(repo), "files": plan["shards"][0]["files"],
        "shard_id": "s1", "timeout_s": 60})
    assert shard["ok"] is True and shard["passed"] == 1
    rep = cs.local_action("tester", "report", {
        "repo_root": str(repo), "shards": [shard], "expected_shards": 1,
        "stage": "release", "out_dir": str(tmp_path / "out")})
    assert rep["ok"] is True and rep["verdict"] == "pass"
    policy = cs.local_action("tester", "policy", {
        "repo_root": str(repo), "stage": "release"})
    assert policy["ok"] is True and policy["stage"] == "release"
