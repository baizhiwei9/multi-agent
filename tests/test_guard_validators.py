# -*- coding: utf-8 -*-
"""#165 P1：required_keys / value 两个新验证器的行为必须有用例钉住。

重点覆盖决定 reflow/fail 走向的分支：
- each 命中 / 缺字段 / 非 dict 节点
- required 传字符串（不能逐字符拆开）
- value 的 ok==true 通过、ok==false drift、缺字段 missing、空 path
- bool 严格比较（1 不能冒充 true）
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

spec = importlib.util.spec_from_file_location(
    "ma_guard", os.path.join(ROOT, "multi_agent/guard.py"))
guard = importlib.util.module_from_spec(spec)
sys.modules["ma_guard"] = guard          # dataclasses 需要模块已注册
spec.loader.exec_module(guard)


def test_required_keys_each_pass():
    res = {"items": {"a": {"x": 1, "y": 2}, "b": {"x": 3, "y": 4}}}
    assert guard._check_required_keys(res, {"path": "items", "each": True,
                                            "required": ["x", "y"]}) is None


def test_required_keys_each_missing():
    res = {"items": {"a": {"x": 1}, "b": {"x": 3, "y": 4}}}
    out = guard._check_required_keys(res, {"path": "items", "each": True,
                                           "required": ["x", "y"]})
    assert out["code"] == "incomplete"
    assert out["detail"]["samples"] == [{"node": "a", "missing": ["y"]}]


def test_required_keys_each_non_dict_node_is_flagged():
    # 「未获取」/null 不能静默跳过，否则写个字符串就逃过检查
    res = {"items": {"a": {"x": 1}, "b": "未获取"}}
    out = guard._check_required_keys(res, {"path": "items", "each": True,
                                           "required": ["x"]})
    assert out["code"] == "incomplete"
    assert out["detail"]["samples"] == [{"node": "b", "missing": ["x"]}]


def test_required_keys_string_required_is_readable_failure():
    out = guard._check_required_keys({"a": 1}, {"required": "company_shares"})
    assert out["code"] == "missing"
    assert "数组" in out["message"]


def test_value_ok_true_passes():
    assert guard._check_value({"ok": True}, {"path": "ok", "equals": True}) is None


def test_value_ok_false_is_drift():
    out = guard._check_value({"ok": False}, {"path": "ok", "equals": True})
    assert out["code"] == "drift"


def test_value_one_is_not_true():
    out = guard._check_value({"ok": 1}, {"path": "ok", "equals": True})
    assert out["code"] == "drift"


def test_value_missing_field():
    out = guard._check_value({"a": 1}, {"path": "ok", "equals": True})
    assert out["code"] == "missing"


def test_value_empty_path_is_missing():
    out = guard._check_value({"ok": False}, {"equals": True})
    assert out["code"] == "missing"
    assert "path" in out["message"]
