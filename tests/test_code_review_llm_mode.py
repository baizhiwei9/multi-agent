"""审查前的模式选项：交互询问、非交互默认关、显式开关、模型输出解析。"""
from __future__ import annotations

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations.code_review import (_ask_llm, _llm_mode,  # noqa: E402
                                                 _parse_json_array)


class _Args:
    def __init__(self, llm=False, no_llm=False):
        self.llm, self.no_llm = llm, no_llm


class _Tty(io.StringIO):
    def isatty(self):
        return True


def test_explicit_flags_win():
    assert _llm_mode(_Args(llm=True)) == "on"
    assert _llm_mode(_Args(no_llm=True)) == "off"


def test_non_tty_defaults_off(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_REVIEW_LLM", "")
    monkeypatch.setattr(sys, "stdin", io.StringIO("2\n"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert _llm_mode(_Args()) == "off"


def test_tty_asks(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_REVIEW_LLM", "")
    monkeypatch.setattr(sys, "stdin", _Tty(""))
    monkeypatch.setattr(sys, "stdout", _Tty(""))
    assert _llm_mode(_Args()) == "ask"


def test_env_can_pin_mode(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_REVIEW_LLM", "on")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert _llm_mode(_Args()) == "on"


def test_ask_defaults_to_off():
    out = io.StringIO()
    assert _ask_llm(io.StringIO("\n"), out) is False
    assert "[2]" in out.getvalue()


def test_ask_accepts_two():
    assert _ask_llm(io.StringIO("2\n"), io.StringIO()) is True
    assert _ask_llm(io.StringIO("1\n"), io.StringIO()) is False


def test_parse_json_array_tolerates_fence():
    text = '说明\n```json\n[{"path": "a.py", "code": "x"}]\n```\n'
    assert _parse_json_array(text) == [{"path": "a.py", "code": "x"}]
    assert _parse_json_array("没有数组") == []
    assert _parse_json_array('["not-a-dict"]') == []