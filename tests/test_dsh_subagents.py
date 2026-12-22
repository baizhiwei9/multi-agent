"""DeepSeek Harness subagent 适配测试：假 dsh SDK runtime + lead 扇出。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from multi_agent.integrations import dsh_subagents as ds


FAKE_DSH = r'''
import json
import os
import sys
import time

record = os.environ.get("FAKE_DSH_RECORD")
mode = os.environ.get("FAKE_DSH_MODE", "ok")
current_prompt = ""

def send(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def log(method, params):
    if not record:
        return
    with open(record, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "method": method,
                             "params": params,
                             "cwd": os.getcwd()}, ensure_ascii=False) + "\n")

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    log(method, params)
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id,
              "result": {"serverInfo": {"name": "fake-dsh", "version": "0"}}})
    elif method == "session/prompt":
        prompt = params.get("contentBlocks", [{}])[0].get("text", "")
        current_prompt = prompt
        if record:
            with open(record + ".prompt", "a", encoding="utf-8") as fh:
                fh.write(prompt + "\n---\n")
        send({"jsonrpc": "2.0", "id": request_id,
              "result": {"messageId": "message-1"}})
    elif method == "session/wait":
        session_id = params.get("sessionId")
        if mode == "timeout":
            time.sleep(5)
            continue
        if mode == "rpc_error":
            send({"jsonrpc": "2.0", "id": request_id,
                  "error": {"code": -32000, "message": "wait boom"}})
            continue
        marker = "## 当前任务\n"
        prompt = current_prompt
        if mode == "empty":
            text = ""
        elif mode == "invalid_json":
            text = "plain text answer"
        elif mode == "fenced":
            text = '```json\n{"ok": true, "from": "fenced"}\n```'
        elif mode == "inner_fail":
            text = json.dumps({"ok": False, "error": "inner_fail"})
        elif mode == "nonzero_exit":
            text = json.dumps({"ok": True, "lost": True})
            send({"jsonrpc": "2.0", "method": "session.event", "params": {
                "sessionId": session_id, "event": {
                    "type": "assistant/message", "seq": 1, "time": 0, "data": {
                        "message": {"role": "assistant",
                                    "content": [{"type": "text", "text": text}]}}}}})
            send({"jsonrpc": "2.0", "method": "session.event", "params": {
                "sessionId": session_id, "event": {
                    "type": "turn/end", "seq": 2, "time": 0,
                    "data": {"turn": 1, "reason": {"kind": "completed"}}}}})
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
            mode = "bad_exit"
            continue
        else:
            task = {}
            if marker in prompt:
                body = prompt.split(marker, 1)[1].lstrip()
                try:
                    task, _ = json.JSONDecoder().raw_decode(body)
                except ValueError:
                    task = {}
            text = json.dumps({
                "ok": True,
                "task": task,
                "role": (task.get("capability") if isinstance(task, dict) else None),
                "saw_role_prompt": "DeepSeek Harness 子代理" in prompt,
            }, ensure_ascii=False)
        reason = {"kind": "error"} if mode == "turn_failed" else {"kind": "completed"}
        if mode == "subagents":
            for idx in (1, 2):
                child = f"child-{idx}"
                send({"jsonrpc": "2.0", "method": "subagent.started", "params": {
                    "parentSessionId": session_id, "childSessionId": child}})
                send({"jsonrpc": "2.0", "method": "subagent.finished", "params": {
                    "provider": "spawn", "agentId": child,
                    "parentSessionId": session_id, "childSessionId": child,
                    "status": "ok", "stopReason": {"kind": "completed"},
                    "lastAssistantMessage": [
                        {"type": "text", "text": f"child {idx} done"}]}})
        send({"jsonrpc": "2.0", "method": "session.event", "params": {
            "sessionId": session_id, "event": {
                "type": "assistant/message", "seq": 1, "time": 0, "data": {
                    "message": {"role": "assistant",
                                "content": [{"type": "text", "text": text}]}}}}})
        send({"jsonrpc": "2.0", "method": "session.event", "params": {
            "sessionId": session_id, "event": {
                "type": "turn/end", "seq": 2, "time": 0,
                "data": {"turn": 1, "reason": reason}}}})
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        if mode == "bad_exit":
            sys.exit(3)
        break
    else:
        send({"jsonrpc": "2.0", "id": request_id,
              "error": {"code": -32601, "message": "unknown method"}})
'''


def _fake_dsh(tmp_path: Path) -> Path:
    script = tmp_path / "fake_dsh.py"
    script.write_text(FAKE_DSH, encoding="utf-8")
    return script


def _records(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _runner(tmp_path: Path, *, mode: str = "ok", timeout_s: float = 10.0,
            record_name: str = "record.jsonl"):
    script = _fake_dsh(tmp_path)
    record = tmp_path / record_name
    runner = ds.DSHSubagentRunner(
        ds.code_review_definitions(),
        command=[sys.executable, str(script)],
        profile=None, cwd=str(tmp_path), timeout_s=timeout_s,
        env={"FAKE_DSH_RECORD": str(record), "FAKE_DSH_MODE": mode},
    )
    return runner, record


def test_runner_roundtrip_uses_sdk_protocol(tmp_path):
    runner, record = _runner(tmp_path)
    out = runner.run("code-reviewer", "## 当前任务\n" + json.dumps({
        "capability": "reviewer", "action": "plan", "params": {"repo_root": str(tmp_path)},
    }), definition=runner.definitions["code-reviewer"])
    assert out["ok"] is True
    assert out["output"]["role"] == "reviewer"
    assert out["session_id"].startswith("session-")
    assert "duration_ms" in out
    recs = _records(record)
    methods = [r["method"] for r in recs]
    assert methods == ["initialize", "session/prompt", "session/wait", "shutdown"]
    init = next(r["params"] for r in recs if r["method"] == "initialize")
    assert init["cwd"] == str(tmp_path.resolve())
    assert init["provider"] == "deepseek-official"
    assert init["model"] == "deepseek-flash"
    prompt = next(r["params"] for r in recs if r["method"] == "session/prompt")
    text = prompt["contentBlocks"][0]["text"]
    assert "## 当前任务" in text
    assert recs[0]["cwd"] == str(tmp_path)


def test_chat_session_returns_native_subagent_events(tmp_path):
    script = _fake_dsh(tmp_path)
    session = ds.DSHChatSession(
        command=[sys.executable, str(script)], profile=None,
        cwd=str(tmp_path), timeout_s=5,
        env={"FAKE_DSH_MODE": "subagents"})
    session.start()
    try:
        out = session.prompt("请作为开发经理使用 subagent 工具开发")
    finally:
        session.close()
    assert out["ok"] is True
    subs = out["subagents"]
    assert {x["childSessionId"] for x in subs["started"]} == {"child-1", "child-2"}
    assert {x["parentSessionId"] for x in subs["started"]} == {session.session_id}
    assert {x["childSessionId"] for x in subs["finished"]} == {"child-1", "child-2"}
    assert {x["summary"] for x in subs["finished"]} == {"child 1 done", "child 2 done"}
    assert all(x["status"] == "ok" for x in subs["finished"])


def test_runner_fenced_and_invalid_json(tmp_path):
    runner, _ = _runner(tmp_path, mode="fenced")
    out = runner.run("reviewer", "hello")
    assert out["ok"] is True and out["output"] == {"ok": True, "from": "fenced"}

    runner, _ = _runner(tmp_path, mode="invalid_json", record_name="invalid.jsonl")
    out = runner.run("reviewer", "hello")
    assert out["ok"] is False and out["error"] == "invalid_json"
    out = runner.run("reviewer", "hello", strict_json=False)
    assert out["ok"] is True and out["output"] == "plain text answer"


def test_runner_empty_turn_failed_and_nonzero(tmp_path):
    runner, _ = _runner(tmp_path, mode="empty")
    assert runner.run("reviewer", "hello")["error"] == "empty_output"

    runner, _ = _runner(tmp_path, mode="turn_failed", record_name="failed.jsonl")
    out = runner.run("reviewer", "hello")
    assert out["ok"] is False and out["error"] == "turn_failed"

    runner, _ = _runner(tmp_path, mode="nonzero_exit", record_name="nonzero.jsonl")
    out = runner.run("reviewer", "hello")
    assert out["ok"] is False and out["error"] == "nonzero_exit"
    assert out["exit_code"] == 3


def test_runner_rpc_error_timeout_and_missing_binary(tmp_path):
    runner, _ = _runner(tmp_path, mode="rpc_error")
    out = runner.run("reviewer", "hello")
    assert out["ok"] is False and out["error"] == "subagent_error"

    runner, _ = _runner(tmp_path, mode="timeout", timeout_s=0.2,
                        record_name="timeout.jsonl")
    started = time.time()
    out = runner.run("reviewer", "hello")
    assert out["ok"] is False and out["error"] == "timeout"
    assert time.time() - started < 4

    missing = ds.DSHSubagentRunner(
        ds.code_review_definitions(), command=[str(tmp_path / "does-not-exist")],
        profile=None)
    out = missing.run("reviewer", "hello")
    assert out["ok"] is False and out["error"] == "dsh_not_found"


def test_bridge_lead_delegate_fans_out_and_keeps_order(tmp_path):
    roles = [
        {"name": "reviewer", "actions": ["plan", "review_group", "merge", "review"]},
        {"name": "tester", "actions": ["run"]},
    ]
    record = tmp_path / "bridge-record.jsonl"
    script = _fake_dsh(tmp_path)
    bridge = ds.DSHSubagentBridge(
        roles,
        definitions=ds.code_review_definitions(),
        lead={"name": "code-lead", "capabilities": ["reviewer", "tester"]},
        runner_kwargs={
            "command": [sys.executable, str(script)],
            "profile": None,
            "cwd": str(tmp_path),
            "env": {"FAKE_DSH_RECORD": str(record), "FAKE_DSH_MODE": "ok"},
        },
    )
    out = bridge.handlers()["code-lead"]["delegate"]({"tasks": [
        {"capability": "reviewer", "action": "plan",
         "params": {"repo_root": str(tmp_path)}},
        {"capability": "tester", "action": "run",
         "params": {"repo_root": str(tmp_path)}},
        {"capability": "reviewer", "action": "merge",
         "params": {"repo_root": str(tmp_path)}},
    ]}, {})
    assert out["ok"] is True and out["failed"] == 0
    assert [r["capability"] for r in out["results"]] == ["reviewer", "tester", "reviewer"]
    assert [r["subagent"] for r in out["results"]] == [
        "code-reviewer", "code-tester", "code-reviewer"]
    assert out["results"][0]["output"]["task"]["action"] == "plan"
    assert out["results"][1]["output"]["role"] == "tester"
    assert all(r["output"]["saw_role_prompt"] for r in out["results"])


def test_bridge_rejects_unknown_action_without_calling_runner(tmp_path):
    runner, record = _runner(tmp_path, record_name="unknown.jsonl")
    bridge = ds.DSHSubagentBridge(
        [{"name": "reviewer", "actions": ["plan"]}],
        definitions=ds.code_review_definitions(), runner=runner)
    out = bridge.handlers()["reviewer"]["plan"]
    assert callable(out)
    # 直接 handler 校验参数；未知动作不会进入 runner。
    res = bridge._invoke("reviewer", "nope", {})
    assert res["ok"] is False and res["error"] == "unknown_action"
    assert not record.exists()


def test_code_review_definitions_and_local_action(tmp_path):
    defs = ds.code_review_definitions()
    by_cap = {d.capabilities[0]: d for d in defs}
    assert by_cap["reviewer"].name == "code-reviewer"
    assert by_cap["tester"].name == "code-tester"
    assert "DeepSeek Harness 子代理" in by_cap["reviewer"].prompt
    assert "dsh_subagents exec --capability reviewer" in by_cap["reviewer"].prompt

    out = ds.local_action("tester", "run", {
        "repo_root": str(tmp_path),
        "cmd": [sys.executable, "-c", "print('1 passed in 0.01s')"],
    })
    assert out["ok"] is True and out["passed"] == 1


def test_exec_cli(tmp_path, capsys):
    rc = ds._main(["exec", "--capability", "tester", "--action", "run",
                   "--params", json.dumps({
                       "repo_root": str(tmp_path),
                       "cmd": [sys.executable, "-c", "print('2 passed')"]})])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["passed"] == 2
