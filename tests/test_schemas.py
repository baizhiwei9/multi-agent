"""产物 schema 层：校验、三档降级、JSON 抠取。

这一层要回答的是"模型输出不合契约之后怎么办"。以前四个入口四种行为
（plan_accept 手写检查、adversary 退规则、audit 记 warn、hub_entry 硬拒），
这里统一成 `accept()` 的三档，输出结构固定，调用方可以预期。
"""
import pytest

from multi_agent.frameworks import schemas

SCHEMA = {
    "type": "object",
    "required": ["stance", "confidence"],
    "properties": {
        "stance": {"type": "string", "enum": ["BULL", "BEAR", "NEUTRAL"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "note": {"type": "string"},
    },
    "additionalProperties": False,
}


def test_validate_pass():
    assert schemas.validate({"stance": "BULL", "confidence": 0.6}, SCHEMA) == []


def test_validate_reports_paths():
    errs = schemas.validate({"stance": "MAYBE", "confidence": 2}, SCHEMA)
    paths = {e["path"] for e in errs}
    assert "$.stance" in paths and "$.confidence" in paths


def test_strict_fails_and_drops_data():
    out = schemas.accept({"stance": "BULL", "confidence": 0.6, "extra": 1},
                         SCHEMA, on_invalid="strict")
    assert out["ok"] is False and out["level"] == "failed" and out["data"] is None
    assert out["findings"]


def test_degrade_drops_extra_and_bad_optional():
    out = schemas.accept({"stance": "BULL", "confidence": 0.6,
                          "extra": 1, "note": 123}, SCHEMA, on_invalid="degrade")
    assert out["ok"] is True and out["level"] == "degraded"
    assert out["data"] == {"stance": "BULL", "confidence": 0.6}, out["data"]
    assert len(out["findings"]) == 2


def test_degrade_fails_when_required_broken():
    """主干（必填/类型）不合规时不能靠剔除蒙混过去。"""
    out = schemas.accept({"stance": "BULL"}, SCHEMA, on_invalid="degrade")
    assert out["ok"] is False and out["level"] == "failed", out
    out2 = schemas.accept({"stance": 3, "confidence": 0.6}, SCHEMA, on_invalid="degrade")
    assert out2["ok"] is False, "必填字段类型错要判 failed，不替调用方编值"


def test_lenient_keeps_data():
    raw = {"stance": "BULL", "confidence": 0.6, "extra": 1}
    out = schemas.accept(raw, SCHEMA, on_invalid="lenient")
    assert out["ok"] is True and out["level"] == "degraded" and out["data"] == raw


def test_unknown_policy_rejected():
    with pytest.raises(ValueError):
        schemas.accept({}, SCHEMA, on_invalid="ignore")


def test_parse_json_fence_and_prose():
    assert schemas.parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert schemas.parse_json('前言 {"a": {"b": 2}} 后记') == {"a": {"b": 2}}
    assert schemas.parse_json("没有 JSON") is None
    assert schemas.parse_json("[1,2]") is None      # 顶层数组不当作对象


def test_parse_json_balanced_braces():
    """串里有 `}` 不能把截取提前截断（旧的 `\\{.*\\}` 正则在这里会多吞或早停）。"""
    text = '{"s": "涨了 } 一下", "n": 1}'
    assert schemas.parse_json(text) == {"s": "涨了 } 一下", "n": 1}


def test_parse_accept_unparsable_is_own_level():
    out = schemas.parse_accept("这不是 JSON", SCHEMA)
    assert out["ok"] is False and out["level"] == "unparsable"
    ok = schemas.parse_accept('{"stance":"BEAR","confidence":0.4}', SCHEMA)
    assert ok["ok"] is True and ok["level"] == "pass" and ok["data"]["stance"] == "BEAR"


def test_validator_injection():
    """需要 `$ref` 的契约由调用方注入 validator，降级语义共用这一份。"""
    schema = {"type": "object", "required": ["ok"],
              "properties": {"ok": {"type": "boolean"}},
              "additionalProperties": False}

    def my_validator(data, _schema):
        ok = set(data) <= {"ok"} and isinstance(data.get("ok"), bool)
        return [] if ok else ["还有不该出现的字段或 ok 类型不对"]

    out = schemas.accept({"ok": True, "extra": 1}, schema, on_invalid="degrade",
                         validator=my_validator)
    assert out["level"] == "degraded" and out["data"] == {"ok": True}, out
    assert schemas.accept({"ok": True}, schema, on_invalid="strict",
                          validator=my_validator)["level"] == "pass"