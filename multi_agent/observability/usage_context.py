"""当前任务上下文：让模型调用账本能回答「哪一轮 / 哪个角色花的钱」。

`llm/chat` 只回 token 数，它不知道这次调用是哪一个 Hub 任务、哪个角色发起的；
而面板要按角色、按轮次（一次派活）算账，就必须把调用方上下文一路带下去。

实现用的是 `contextvars`：AgentRuntime 在调用 handler 前进入一个作用域，
同一线程里嵌套的 `llm.chat` 都能读到；handler 返回时自动还原，线程池复用
线程也不会串账。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator

FIELDS = ("task_id", "agent_id", "capability", "action", "round", "app")

_CTX: ContextVar[Dict[str, str]] = ContextVar("multi_agent_usage_context", default={})


def current() -> Dict[str, str]:
    """当前作用域的字段副本；没有作用域时返回空 dict。"""
    return dict(_CTX.get() or {})


@contextmanager
def scope(**fields: Any) -> Iterator[Dict[str, str]]:
    """进入一个任务作用域；未传的字段从外层继承，退出时还原。"""
    merged = current()
    for key in FIELDS:
        value = fields.get(key)
        if value is not None and str(value).strip():
            merged[key] = str(value).strip()
    token = _CTX.set(merged)
    try:
        yield merged
    finally:
        _CTX.reset(token)
