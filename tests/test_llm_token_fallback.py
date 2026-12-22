# -*- coding: utf-8 -*-
"""模型 Key 的回落边界：显式指定的那一家缺 Key 时，不许拿别家 Key 顶上。

起因：#93 把 `debate` 档切到 DeepSeek 官方，token 写成 `${ENV:DEEPSEEK_TOKEN}`。
原来 `profile_config()` 在解析为空后会继续回落 `LLM_TOKEN`——即把硅基的 Key
塞进发往 api.deepseek.com 的请求头：轻则 401、每个席位白跑一次，重则把 A 家
的 Key 交给 B 家。这里守住「显式占位符未设置 → 不回退、直接降级」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from multi_agent.integrations import llm as L  # noqa: E402


def _write_config(tmp_path: Path, profiles: dict) -> Path:
    path = tmp_path / "llm.json"
    path.write_text(json.dumps({
        "default": {"backend": "http", "url": "https://api.siliconflow.cn/v1",
                    "model": "flash", "token": "${ENV:LLM_TOKEN}"},
        "profiles": profiles,
    }, ensure_ascii=False), encoding="utf-8")
    return path


def test_explicit_profile_key_missing_does_not_fall_back(tmp_path, monkeypatch):
    path = _write_config(tmp_path, {
        "debate": {"url": "https://api.deepseek.com/v1", "model": "deepseek-reasoner",
                   "token": "${ENV:DEEPSEEK_TOKEN}"},
    })
    monkeypatch.setenv("MULTI_AGENT_LLM_CONFIG", str(path))
    monkeypatch.setenv("LLM_TOKEN", "sk-siliconflow")
    monkeypatch.delenv("DEEPSEEK_TOKEN", raising=False)

    prof = L.profile_config("debate")
    assert prof["token"] == ""                              # 不拿 LLM_TOKEN 顶
    assert prof["token_source"] == "none"
    assert prof["token_missing_env"] == "DEEPSEEK_TOKEN"

    fn, backend, reason = L.resolve({"profile": "debate"})
    assert fn is None and backend == "http"
    assert "DEEPSEEK_TOKEN" in reason and "不回退" in reason


def test_explicit_profile_key_wins_when_set(tmp_path, monkeypatch):
    path = _write_config(tmp_path, {
        "debate": {"url": "https://api.deepseek.com/v1", "model": "deepseek-reasoner",
                   "token": "${ENV:DEEPSEEK_TOKEN}"},
    })
    monkeypatch.setenv("MULTI_AGENT_LLM_CONFIG", str(path))
    monkeypatch.setenv("LLM_TOKEN", "sk-siliconflow")
    monkeypatch.setenv("DEEPSEEK_TOKEN", "sk-official")

    prof = L.profile_config("debate")
    assert prof["token"] == "sk-official"
    assert prof["token_source"] == "env:DEEPSEEK_TOKEN"
    assert prof["token_missing_env"] == ""
    fn, backend, reason = L.resolve({"profile": "debate"})
    assert callable(fn) and backend == "http" and reason == ""


def test_literal_empty_token_still_falls_back(tmp_path, monkeypatch):
    """老部署的 `token: ""` 仍按文档回落 LLM_TOKEN —— 这次只收紧显式占位符。"""
    path = _write_config(tmp_path, {"chat": {"token": ""}})
    monkeypatch.setenv("MULTI_AGENT_LLM_CONFIG", str(path))
    monkeypatch.setenv("LLM_TOKEN", "sk-legacy")
    monkeypatch.delenv("DEEPSEEK_TOKEN", raising=False)

    prof = L.profile_config("chat")
    assert prof["token"] == "sk-legacy"
    assert prof["token_source"] == "env:LLM_TOKEN"
    assert prof["token_missing_env"] == ""
    fn, _, reason = L.resolve({"profile": "chat"})
    assert callable(fn) and reason == ""


def test_app_local_overlay_overrides_profile_token(tmp_path, monkeypatch):
    """每个 app 的私有配置可通过 MULTI_AGENT_LLM_LOCAL 覆盖 main/local 配置。"""
    path = _write_config(tmp_path, {
        "chat": {"url": "https://api.siliconflow.cn/v1",
                 "model": "flash", "token": "${ENV:LLM_TOKEN}"},
    })
    overlay = tmp_path / "app-llm.local.json"
    overlay.write_text(json.dumps({
        "default": {"url": "http://127.0.0.1:3080/akllm/v1"},
        "profiles": {"chat": {"token": "ak-dsh-local"}},
    }), encoding="utf-8")
    monkeypatch.setenv("MULTI_AGENT_LLM_CONFIG", str(path))
    monkeypatch.setenv("MULTI_AGENT_LLM_LOCAL", str(overlay))
    monkeypatch.delenv("LLM_TOKEN", raising=False)

    prof = L.profile_config("chat")
    assert prof["token"] == "ak-dsh-local"
    assert prof["token_source"] == "inline"
    loaded = L.load_config()
    assert loaded["_app_local_path"].endswith("app-llm.local.json")


def test_profile_config_exposes_max_tokens(tmp_path, monkeypatch):
    path = _write_config(tmp_path, {"planner": {"max_tokens": 16000}})
    monkeypatch.setenv("MULTI_AGENT_LLM_CONFIG", str(path))
    assert L.profile_config("planner")["max_tokens"] == 16000


def test_status_excludes_profile_missing_its_key(tmp_path, monkeypatch):
    """自检里「有端点但缺自家 Key」不该算 ready，并列出缺的变量名。"""
    path = _write_config(tmp_path, {
        "debate": {"url": "https://api.deepseek.com/v1", "model": "deepseek-reasoner",
                   "token": "${ENV:DEEPSEEK_TOKEN}"},
    })
    monkeypatch.setenv("MULTI_AGENT_LLM_CONFIG", str(path))
    monkeypatch.setenv("LLM_TOKEN", "sk-siliconflow")
    monkeypatch.delenv("DEEPSEEK_TOKEN", raising=False)

    st = L.status()
    assert "debate" not in st["ready_profiles"]
    assert st["missing_token_env"] == {"debate": "DEEPSEEK_TOKEN"}
    assert "sk-siliconflow" not in json.dumps(st)      # 自检不回显 Key
