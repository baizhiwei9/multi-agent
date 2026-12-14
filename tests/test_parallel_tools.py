"""同轮工具调用的并行口径：默认串行、开了只读并发、写工具永远保序。

为什么专门测这三条
------------------
并行是"执行方式"的改动，很容易顺手改掉语义（谁先跑、结果按谁排）。这里逐条钉住：
1. 不传 `parallel_tools` 时必须与旧版逐字一致（串行、trace 里 parallel=False）；
2. 只读工具并行时确实并发（峰值 > 1），且回填顺序仍按 calls 下标；
3. 写工具即使在并发模式下也按声明顺序串行，不能和只读混在一个池里。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List

import pytest

from multi_agent.integrations import llm
from multi_agent.projects.base import PARALLEL_DEFAULTS, normalize_parallel


def _calls(names: List[str]) -> List[Dict[str, Any]]:
    return [{"id": f"c{i}", "type": "function",
             "function": {"name": n, "arguments": "{}"}} for i, n in enumerate(names)]


def _caller(names: List[str]):
    """第一轮回这些 tool_call，第二轮回文本收尾。"""
    state = {"n": 0}

    def call(messages, tools):  # noqa: ANN001
        state["n"] += 1
        if state["n"] == 1:
            return {"content": "", "tool_calls": _calls(names)}
        return {"content": "done", "tool_calls": []}

    return call


def _probe(sleep_s: float = 0.08) -> Dict[str, Any]:
    """记录并发峰值与执行顺序的工具实现工厂。"""
    lock = threading.Lock()
    live = {"now": 0, "peak": 0}
    log: List[str] = []

    def make(name: str):
        def impl(args):  # noqa: ANN001
            with lock:
                live["now"] += 1
                live["peak"] = max(live["peak"], live["now"])
                log.append(name)
            time.sleep(sleep_s)
            with lock:
                live["now"] -= 1
            return {"name": name, "log_index": len(log) - 1}

        return impl

    return {"make": make, "live": live, "log": log}


def _run(names: List[str], sleep_s: float = 0.08, **params) -> Dict[str, Any]:
    probe = _probe(sleep_s)
    impls = {n: probe["make"](n) for n in names}
    out = llm.chat({"prompt": "go", "system": "",
                    "tools": [{"type": "function", "function": {"name": n}} for n in names],
                    "tool_impls": impls, "tool_caller": _caller(names), **params})
    out["_probe"] = probe
    return out


def test_default_is_serial_and_unchanged():
    out = _run(["read_a", "read_b", "read_c", "write_x"])
    assert out["ok"] and out["text"] == "done"
    assert out["tool_parallel"] == 0, "没开并行就不该声称并行过"
    assert out["tool_calls"] == 4
    assert out["_probe"]["live"]["peak"] == 1
    assert all(not t["parallel"] for t in out["tool_trace"])


def test_readonly_calls_run_in_parallel():
    out = _run(["read_a", "read_b", "read_c"], parallel_tools=3)
    assert out["ok"]
    assert out["tool_parallel"] == 1, "一轮里真并发过，要能被审计看到"
    assert out["_probe"]["live"]["peak"] >= 2, "三个只读工具应当同时在飞"
    assert all(t["parallel"] for t in out["tool_trace"])


def test_tool_messages_keep_declared_order():
    out = _run(["read_a", "read_b", "search_c"], parallel_tools=3)
    # 回填给模型的 tool 消息必须按 calls 下标，而不是按完成先后
    assert [t["tool"] for t in out["tool_trace"]] == ["read_a", "read_b", "search_c"]


def test_writes_stay_serial_even_when_parallel_on():
    names = ["read_a", "write_db", "read_b", "write_file"]
    out = _run(names, parallel_tools=4)
    assert out["ok"]
    trace = out["tool_trace"]
    assert [t["parallel"] for t in trace] == [True, False, True, False]
    # 两个写工具按声明顺序执行（写之间不能乱序）
    writes = [t["tool"] for t in trace if not t["parallel"]]
    assert writes == ["write_db", "write_file"]


def test_single_call_is_not_parallel():
    out = _run(["read_a"], parallel_tools=3)
    assert out["tool_parallel"] == 0
    assert out["_probe"]["live"]["peak"] == 1


def test_unknown_tool_and_bad_args_still_degrade():
    impls = {"read_a": lambda args: {"ok": 1}}
    calls = [{"id": "c0", "type": "function",
              "function": {"name": "read_a", "arguments": "{}"}},
             {"id": "c1", "type": "function",
              "function": {"name": "nope", "arguments": "{}"}},
             {"id": "c2", "type": "function",
              "function": {"name": "read_a", "arguments": "{bad"}}]
    state = {"n": 0}

    def caller(messages, tools):  # noqa: ANN001
        state["n"] += 1
        return ({"content": "", "tool_calls": calls} if state["n"] == 1
                else {"content": "done", "tool_calls": []})

    out = llm.chat({"prompt": "go", "tools": [{"type": "function"}],
                    "tool_impls": impls, "tool_caller": caller, "parallel_tools": 3})
    assert out["ok"]
    errors = [t.get("error") for t in out["tool_trace"]]
    assert errors[1] == "unknown_tool"
    assert errors[2] == "bad_arguments"


def test_normalize_parallel_defaults_and_bounds():
    assert normalize_parallel() == PARALLEL_DEFAULTS
    assert normalize_parallel({"waves": 4, "tool_calls": 3})["waves"] == 4
    with pytest.raises(ValueError):
        normalize_parallel({"waves": 0})
    with pytest.raises(ValueError):
        normalize_parallel({"tool_calls": 99})
    with pytest.raises(ValueError):
        normalize_parallel({"nope": 1})
    with pytest.raises(ValueError):
        normalize_parallel([1, 2])


def test_project_parallel_config_is_opt_in():
    from multi_agent.projects.base import Project

    class Plain(Project):
        name = "plain"

    class Par(Project):
        name = "par"
        default_params = {"parallel": {"waves": 4, "tool_calls": 3}}

    assert Plain().parallel_config()["waves"] == 1, "不声明就是串行"
    assert Par().parallel_config()["tool_calls"] == 3
    assert Par().describe()["parallel"]["waves"] == 4