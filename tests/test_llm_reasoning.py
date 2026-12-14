"""推理强度（reasoning）：配置写了才发，端点不认识就退一次并记住。

三种字段形态都支持：OpenAI 系 `reasoning_effort`、网关 `reasoning` / `thinking`。
不硬编码某一家的行为——端点回 400/422 时去掉字段重发一次，并把该档记进
`http_caller._reasoning_unsupported`，后续不再撞。
"""
import json

import pytest

from multi_agent.integrations import llm as L


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def read(self):
        return json.dumps(self._p).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _HTTPError(Exception):
    def __init__(self, code):
        self.code = code


@pytest.fixture(autouse=True)
def _clean():
    L.http_caller._reasoning_unsupported = set()
    yield
    L.http_caller._reasoning_unsupported = set()


def test_planner_profile_declares_pro_and_effort():
    p = L.profile_config("planner")
    assert "V4-Pro" in p["model"]
    assert p["reasoning_effort"] == "high"


def test_reasoning_effort_is_sent_and_reasoning_kept(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["payload"] = json.loads(req.data.decode())
        return _Resp({"choices": [{"message": {"content": "ok",
                                               "reasoning_content": "先看目标再拆三步"}}]})

    monkeypatch.setattr(L.urllib.request, "urlopen", fake_urlopen)
    call = L.http_caller(url="http://x/v1", model="m", token="t", profile="planner")
    assert call("hi") == "ok"
    assert seen["payload"]["model"] == "m"
    assert seen["payload"]["reasoning_effort"] == "high"
    assert call.last_reasoning == "先看目标再拆三步"


def test_unsupported_field_dropped_once_and_remembered(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=None):
        payload = json.loads(req.data.decode())
        calls.append(payload)
        if len(calls) == 1:
            raise _HTTPError(400)
        return _Resp({"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(L.urllib.request, "urlopen", fake_urlopen)
    call = L.http_caller(url="http://x/v1", model="m", token="t", profile="planner")
    assert call("hi") == "ok"
    assert "reasoning_effort" in calls[0]
    assert "reasoning_effort" not in calls[1]          # 去掉字段重发
    assert "planner" in L.http_caller._reasoning_unsupported
    call("again")
    assert "reasoning_effort" not in calls[-1]         # 之后不再撞


def test_no_reasoning_config_sends_nothing(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["payload"] = json.loads(req.data.decode())
        return _Resp({"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(L.urllib.request, "urlopen", fake_urlopen)
    call = L.http_caller(url="http://x/v1", model="m", token="t", profile="detective_fast")
    call("hi")
    for k in ("reasoning_effort", "reasoning", "thinking"):
        assert k not in seen["payload"]                # 不配就不发，旧行为不变

def test_chat_with_tools_type_hints_resolve():
    """#131 回归：llm.py 的 List 注解必须能被 typing.get_type_hints 解析。"""
    import typing

    hints = typing.get_type_hints(L._chat_with_tools)
    assert "tools" in hints
    assert typing.get_origin(hints["tools"]) is list
