"""工具席模型开关：**默认关**是这条契约的核心。

重点不是"能不能开"，而是漏配、写错、坏 JSON 都不许意外烧 token：
只有明确真值才算开，未登记一律关；关的时候 `maybe_chat` 不碰模型。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from multi_agent.frameworks import tool_roles as TR

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "config" / "detective_panel.json"


def _cfg(tmp_path: Path, roles: dict) -> str:
    p = tmp_path / "panel.json"
    p.write_text(json.dumps({"tool_roles": roles}, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_repo_config_keeps_tool_roles_off():
    """仓库自带的配置：三席都关，0 token。改了这里会直接反映在账单上，必须断言。"""
    table = TR.load(str(CFG))
    for name in ("verifier", "event_study", "scenario"):
        assert name in table, f"{name} 没在 config/detective_panel.json 里登记"
        assert table[name]["llm"] is False, f"{name} 的 llm 必须是 false"
    assert TR.llm_enabled("verifier", table) is False
    assert TR.llm_enabled("event_study", table) is False
    assert TR.llm_enabled("scenario", table) is False


def test_path_tells_where_the_answer_comes_from():
    """path 要能区分「规则/取数」与「纯算法」，报告里据此说明结论来源。"""
    table = TR.load(str(CFG))
    assert TR.role("verifier", table)["path"] == "rule"
    assert TR.role("event_study", table)["path"] == "algo"
    assert TR.role("scenario", table)["path"] == "algo"


def test_unregistered_role_is_off():
    """没登记的角色按关处理——忘配一个角色，不该悄悄产生账单。"""
    assert TR.llm_enabled("no_such_role", {}) is False
    spec = TR.role("no_such_role", {})
    assert spec["llm"] is False and spec["path"] == "rule"
    assert TR.profile("no_such_role", {}) == "chat"


def test_missing_and_broken_config_do_not_raise(tmp_path):
    """配置不存在或坏 JSON：返回空表走关，不能把整条报告链路干掉。"""
    assert TR.load(str(tmp_path / "absent.json")) == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert TR.load(str(bad)) == {}
    assert TR.llm_enabled("verifier", TR.load(str(bad))) is False


def test_only_explicit_truthy_opens(tmp_path):
    """`"false"` 字符串、0、空串都不算开；只有明确的真值才算开。

    注意用**列表**而不是 dict：`{True: ..., 1: ...}` 在 Python 里键会碰撞
    （`True == 1` 且 hash 相同），会把 int 分支的用例悄悄吞掉。
    """
    cases = [
        (True, True), (1, True), (1.0, True), ("true", True), ("TRUE", True),
        ("1", True), ("yes", True), ("on", True), ("y", True), (" yes ", True),
        (False, False), (0, False), (0.0, False), ("0", False), ("false", False),
        ("no", False), ("", False), (None, False), ("maybe", False),
    ]
    for raw, want in cases:
        path = _cfg(tmp_path, {"verifier": {"llm": raw}})
        got = TR.llm_enabled("verifier", TR.load(path))
        assert got is want, f"llm={raw!r} 应该是 {want}，实际 {got}"


def test_direct_cfg_is_normalized_too():
    """绕过 load() 直接传已解析的 tool_roles 段，也必须归一化——否则 `"false"` 会烧 token。"""
    assert TR.llm_enabled("verifier", {"verifier": {"llm": "false"}}) is False
    assert TR.llm_enabled("verifier", {"verifier": {"llm": 0}}) is False
    assert TR.llm_enabled("verifier", {"verifier": {"llm": "yes"}}) is True

    calls = []

    def chat_fn(payload):
        calls.append(payload)
        return {"text": "不该出现"}

    out = TR.maybe_chat("verifier", "sys", "prompt", chat_fn=chat_fn,
                        cfg={"verifier": {"llm": "false"}})
    assert calls == [] and out["skipped"] is True


def test_underscore_keys_are_skipped(tmp_path):
    """`_doc` 之类的注释键不是角色。"""
    path = _cfg(tmp_path, {"_doc": "说明", "verifier": {"llm": False}})
    table = TR.load(path)
    assert list(table) == ["verifier"]


def test_maybe_chat_skips_model_when_off(tmp_path):
    """关的时候绝不能碰模型：chat_fn 一次都不许被调。"""
    calls = []

    def chat_fn(payload):
        calls.append(payload)
        return {"text": "不该出现"}

    path = _cfg(tmp_path, {"verifier": {"llm": False, "path": "rule"}})
    out = TR.maybe_chat("verifier", "sys", "prompt",
                        chat_fn=chat_fn, cfg=TR.load(path))
    assert calls == []
    assert out["skipped"] is True and out["llm"] is False
    assert out["path"] == "rule"
    assert "tool_roles.verifier.llm=false" in out["reason"]


def test_maybe_chat_calls_model_when_on(tmp_path):
    """开的时候按 profile 调模型，并把开关状态回传给调用方记账。"""
    seen = {}

    def chat_fn(payload):
        seen.update(payload)
        return {"text": "增强结果", "usage": {"total_tokens": 12}}

    path = _cfg(tmp_path, {"verifier": {"llm": True, "profile": "detective_fast"}})
    out = TR.maybe_chat("verifier", "sys", "prompt",
                        chat_fn=chat_fn, cfg=TR.load(path))
    assert seen["profile"] == "detective_fast"
    assert seen["system"] == "sys" and seen["prompt"] == "prompt"
    assert out["text"] == "增强结果"
    assert out["llm"] is True and out["profile"] == "detective_fast"
    assert "skipped" not in out


def test_unregistered_reason_says_so():
    """未登记不是「配置写了 false」：原因要写明未登记，便于报告解释。"""
    out = TR.maybe_chat("ghost", "sys", "prompt", chat_fn=lambda p: {"text": "x"}, cfg={})
    assert out["skipped"] is True and out["registered"] is False
    assert "未在 tool_roles 里登记" in out["reason"]

    spec = TR.role("ghost", {})
    assert spec["registered"] is False and spec["llm"] is False


def test_result_shape_is_same_on_and_off(tmp_path):
    """开/关两侧都带 llm / profile / role / path，调用方不用分支取字段。"""
    off = TR.maybe_chat("verifier", "s", "p", chat_fn=lambda p: {"text": "x"},
                        cfg=TR.load(_cfg(tmp_path, {"verifier": {"llm": False}})))
    for key in ("llm", "profile", "role", "path"):
        assert key in off, key
    on = TR.maybe_chat("verifier", "s", "p", chat_fn=lambda p: {"text": "x"},
                       cfg=TR.load(_cfg(tmp_path, {"verifier": {"llm": True}})))
    for key in ("llm", "profile", "role", "path"):
        assert key in on, key
    assert on["role"] == "verifier"


def test_chat_fn_exception_becomes_degraded(tmp_path):
    """模型调用抛错不能把报告链路炸掉：转成 degraded 回传。"""
    def boom(payload):
        raise RuntimeError("端点炸了")

    path = _cfg(tmp_path, {"verifier": {"llm": True}})
    out = TR.maybe_chat("verifier", "sys", "prompt", chat_fn=boom, cfg=TR.load(path))
    assert out["ok"] is False and out["degraded"] is True
    assert "RuntimeError" in out["error"] and "端点炸了" in out["error"]
    assert out["llm"] is True and out["role"] == "verifier"


def test_chat_fn_returning_non_dict_is_degraded(tmp_path):
    """自定义 chat_fn 返回 None/字符串时按 degraded 处理，不让 `**out` 抛 TypeError。"""
    path = _cfg(tmp_path, {"verifier": {"llm": True}})
    out = TR.maybe_chat("verifier", "sys", "prompt", chat_fn=lambda p: None,
                        cfg=TR.load(path))
    assert out["ok"] is False and out["degraded"] is True
    assert "None" in out["error"]


def test_env_var_can_point_elsewhere(tmp_path, monkeypatch):
    """`PANEL_CONFIG` 指到别的 panel，开关也跟着走（不读死默认路径）。"""
    path = _cfg(tmp_path, {"verifier": {"llm": True}})
    monkeypatch.setenv("PANEL_CONFIG", path)
    assert TR.llm_enabled("verifier") is True
    monkeypatch.setenv("PANEL_CONFIG", str(tmp_path / "absent.json"))
    assert TR.llm_enabled("verifier") is False