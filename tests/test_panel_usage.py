# -*- coding: utf-8 -*-
"""panel 的发言/裁决要把 usage 带回上层。

起因：#89 在 trade_agent 里按回包 `usage` 记账，但 `speak()` / `verdict()` 把
`llm.chat()` 的 `usage` 丢掉了——经理汇总、经理终裁、整场辩论因此一条账都
记不上，成本表只剩研究员和审计两行。#91 的「按模型分桶」只有在 usage 真的
回得去时才生效，所以这里守住出口。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from examples.detective_panel import project as panel  # noqa: E402

FAKE = {"text": "立场：BULL 2026-12-02 上证 3200 点，成交额 1.2 万亿",
        "model": "deepseek-ai/DeepSeek-V4.1-Flash",
        "usage": {"prompt_tokens": 1200, "completion_tokens": 80, "cached_tokens": 300}}


def _with_fake(fn):
    original = panel._ask_llm
    panel._ask_llm = lambda profile, system, prompt: dict(FAKE)
    try:
        return fn()
    finally:
        panel._ask_llm = original


def test_speak_returns_usage_and_model():
    out = _with_fake(lambda: panel.speak(dict(panel.DETECTIVES[0]), {"topic": "测试"}))
    assert out["usage"] == {"prompt_tokens": 1200, "completion_tokens": 80,
                            "cached_tokens": 300}
    assert out["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert out["usage"]["prompt_tokens"] > 0   # 上层 ledger 认的是 token 数


def test_verdict_returns_usage():
    out = _with_fake(lambda: panel.verdict({"topic": "测试"}))
    assert out["usage"]["prompt_tokens"] == 1200
    assert out["usage"]["completion_tokens"] == 80
    assert out["decision"] in ("APPROVE", "REJECT", "MODIFY")
