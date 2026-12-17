"""产物 schema 层：一份校验器 + 一条统一的降级路。

为什么需要这一层
----------------
"模型输出不合契约"这件事在仓库里以前有四种处理：`plan_accept` 手写 dict 检查、
`adversary.decide` 解析失败退回规则判定、`audit.audit_report_llm` 解析失败记 warn、
`debate_stock` 的裁决校验 schema 错直接硬拒。四种行为都各有理由，但调用方
**无法预期**：同一句坏 JSON 在不同入口得到不同后果，也很难说清"这次降级了没有"。

这里只做两件事：
· `validate` —— 判，不改。返回 findings（空 = 通过）。
· `accept`   —— 按 `on_invalid` 三档决定"不通过之后怎么办"，输出结构统一：
    `{"ok", "level", "findings", "data", "reason"}`
    - `strict`  ：不通过即 `ok=False, level="failed"`，data 置空；
    - `degrade` ：先 `prune` 掉不合规的非必填字段，再看剩下的是否合规；
                  主干（required / type）仍不合规 → failed，否则 `level="degraded"`；
    - `lenient` ：只记录 findings，数据原样放行，`level="degraded"`（有 findings 时）。

`parse_json` 负责从模型回包里抠 JSON（容忍 ```json 围栏与前后废话），
`parse_accept` 把"抠 JSON → 校验 → 降级"串成一步，是各入口应该共用的那一个函数。

支持的关键字（draft-07 子集）
----------------------------
`type`、`required`、`properties`、`additionalProperties`（bool）、`items`、
`minItems`/`maxItems`、`enum`、`const`、`pattern`、`minLength`/`maxLength`、
`minimum`/`maximum`、组合子 `allOf`/`anyOf`/`oneOf`（分支各自校验、只报聚合结论）。

**不支持 `$ref`**：框架这一层只校验内联 schema。需要 `$ref` 与 `#/definitions`
的契约（例如应用侧 `contracts/*.schema.json`）由调用方注入自己的 validator
（`accept(..., validator=fn)`），降级语义仍然共用这一份。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional

Finding = Dict[str, str]

Finding.__doc__ = "一条不合规：`{\"path\": \"$.a[0]\", \"message\": \"...\"}`"

#: 三档策略（拼错要报错，不静默按默认处理）
ON_INVALID = ("strict", "degrade", "lenient")

_JSON_FENCE = re.compile(r"^```(?:json)?|```$", re.M)


# ---------------------------------------------------------------- 校验
def _type_ok(value: Any, want: str) -> bool:
    if want == "object":
        return isinstance(value, dict)
    if want == "array":
        return isinstance(value, list)
    if want == "string":
        return isinstance(value, str)
    if want == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if want == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if want == "boolean":
        return isinstance(value, bool)
    if want == "null":
        return value is None
    return True                       # 不认识的 type 不拦（不假装校验过）


def _validate(value: Any, schema: Dict[str, Any], path: str,
              errors: List[Finding]) -> None:
    if not isinstance(schema, dict):
        return
    want = schema.get("type")
    if isinstance(want, str) and not _type_ok(value, want):
        errors.append({"path": path or "$", "message": f"type 应为 {want}，实际 {type(value).__name__}"})
        return                        # 类型都不对，再往下判没有意义
    if "const" in schema and value != schema["const"]:
        errors.append({"path": path or "$", "message": f"const 应为 {schema['const']!r}"})
    enum = schema.get("enum")
    if isinstance(enum, list) and enum and value not in enum:
        errors.append({"path": path or "$", "message": f"不在 enum {enum!r} 内：{value!r}"})
    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            errors.append({"path": path or "$", "message": f"长度 {len(value)} < {schema['minLength']}"})
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            errors.append({"path": path or "$", "message": f"长度 {len(value)} > {schema['maxLength']}"})
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if not re.search(pattern, value):
                    errors.append({"path": path or "$", "message": f"不匹配 pattern {pattern}"})
            except re.error:
                pass                  # 正则本身写错：不当作数据错
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append({"path": path or "$", "message": f"{value} < minimum {schema['minimum']}"})
        if "maximum" in schema and value > schema["maximum"]:
            errors.append({"path": path or "$", "message": f"{value} > maximum {schema['maximum']}"})

    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for key in schema.get("required") or []:
            if key not in value:
                errors.append({"path": f"{path}.{key}" if path else f"$.{key}",
                               "message": "缺必填字段"})
        for key, sub in props.items():
            if key in value:
                _validate(value[key], sub, f"{path}.{key}" if path else f"$.{key}", errors)
        addl = schema.get("additionalProperties")
        if addl is False:
            extra = [k for k in value if k not in props]
            if extra:
                errors.append({"path": path or "$",
                               "message": f"不允许的额外字段：{sorted(extra)}"})

    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            errors.append({"path": path or "$", "message": f"元素数 {len(value)} < {schema['minItems']}"})
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            errors.append({"path": path or "$", "message": f"元素数 {len(value)} > {schema['maxItems']}"})
        items = schema.get("items")
        if isinstance(items, dict):
            for i, item in enumerate(value):
                _validate(item, items, f"{path}[{i}]", errors)

    for sub in schema.get("allOf") or []:
        _validate(value, sub, path, errors)
    for key in ("anyOf", "oneOf"):
        branches = schema.get(key)
        if not isinstance(branches, list) or not branches:
            continue
        hits = 0
        for sub in branches:
            sub_errors: List[Finding] = []
            _validate(value, sub, path, sub_errors)
            if not sub_errors:
                hits += 1
        if key == "anyOf" and hits == 0:
            errors.append({"path": path or "$", "message": "anyOf 没有任何一支通过"})
        if key == "oneOf" and hits != 1:
            errors.append({"path": path or "$", "message": f"oneOf 通过 {hits} 支（应恰好 1 支）"})


def validate(value: Any, schema: Dict[str, Any], *, max_errors: int = 8) -> List[Finding]:
    """按 schema 校验任意值，返回 findings（空 = 通过）。只判不改。"""
    errors: List[Finding] = []
    _validate(value, schema, "$", errors)
    return errors[:max_errors]


# ---------------------------------------------------------------- 降级
def prune(value: Any, schema: Dict[str, Any]) -> Any:
    """剔掉"不合规且非必填"的字段/元素，保留主干。

    只动两类：object 里 `additionalProperties=false` 的额外键、以及自身类型
    与 schema 不符且不在 `required` 里的键。数组逐项处理。删不掉的（必填、
    类型错的主干）原样留着，交给 `accept` 判 failed —— **不替调用方编值**。
    """
    if not isinstance(schema, dict):
        return value
    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = set(schema.get("required") or [])
        out: Dict[str, Any] = {}
        for key, item in value.items():
            if key not in props:
                if schema.get("additionalProperties") is False:
                    continue
                out[key] = item
                continue
            sub = props[key]
            want = (sub or {}).get("type") if isinstance(sub, dict) else None
            if isinstance(want, str) and not _type_ok(item, want) and key not in required:
                continue              # 非必填且类型不符：删掉，别让下游拿到错类型
            out[key] = prune(item, sub) if isinstance(sub, dict) else item
        return out
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            return [prune(x, items) for x in value]
        return value
    return value


def accept(value: Any, schema: Optional[Dict[str, Any]] = None, *,
           on_invalid: str = "degrade",
           validator: Optional[Callable[[Any, Dict[str, Any]], Iterable[Any]]] = None,
           reason: str = "") -> Dict[str, Any]:
    """校验 + 按 `on_invalid` 决定后果，返回统一结构。

    `validator` 给了就用它校验（例如需要 `$ref` 的应用侧契约），findings
    统一成 `{"path","message"}`；没给就用本模块的 `validate`。
    `schema` 与 `validator` 都给时，validator 优先。
    """
    if on_invalid not in ON_INVALID:
        raise ValueError(f"on_invalid 只能是 {ON_INVALID}，收到 {on_invalid!r}")
    if schema is None and validator is None:
        return {"ok": True, "level": "pass", "findings": [], "data": value, "reason": reason}

    def _check(target: Any) -> List[Finding]:
        if validator is not None:
            raw = list(validator(target, schema or {}))
            out: List[Finding] = []
            for item in raw:
                if isinstance(item, dict):
                    out.append({"path": str(item.get("path") or "$"),
                                "message": str(item.get("message") or "")})
                else:
                    out.append({"path": "$", "message": str(item)})
            return out
        return validate(target, schema or {})

    findings = _check(value)
    if not findings:
        return {"ok": True, "level": "pass", "findings": [], "data": value, "reason": reason}

    if on_invalid == "strict":
        return {"ok": False, "level": "failed", "findings": findings, "data": None,
                "reason": reason or "schema 不通过（strict）"}

    if on_invalid == "lenient":
        return {"ok": True, "level": "degraded", "findings": findings, "data": value,
                "reason": reason or "schema 不通过（lenient：只记录，不改数据）"}

    pruned = prune(value, schema or {})
    rest = _check(pruned)
    if rest:
        return {"ok": False, "level": "failed", "findings": rest, "data": None,
                "reason": ((reason + "；" if reason else "")
                           + "剔除不合规非必填字段后主干仍不合规")}
    return {"ok": True, "level": "degraded", "findings": findings, "data": pruned,
            "reason": ((reason + "；" if reason else "")
                       + f"剔除了 {len(findings)} 处不合规非必填字段")}


# ---------------------------------------------------------------- 解析
def parse_json(text: Any) -> Optional[Dict[str, Any]]:
    """从模型回包里抠出第一个 JSON 对象（容忍 ```json 围栏与前后废话）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = _JSON_FENCE.sub("", raw).strip()
    start = raw.find("{")
    if start < 0:
        return None
    # 逐层收尾：从第一个 '{' 起按括号配平截取，避免把后面的散文一起吃进去
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(raw[start:i + 1])
                except json.JSONDecodeError:
                    return None
                return data if isinstance(data, dict) else None
    return None


def parse_accept(text: Any, schema: Optional[Dict[str, Any]] = None, *,
                 on_invalid: str = "degrade",
                 validator: Optional[Callable[[Any, Dict[str, Any]], Iterable[Any]]] = None
                 ) -> Dict[str, Any]:
    """抠 JSON → 校验 → 降级，一步到位。

    解析失败单独成档：`level="unparsable"`、`ok=False`（调用方据此走自己的
    兜底，例如 `adversary` 退回规则判定、`audit` 记 warn），**不假装通过**。
    """
    data = parse_json(text)
    if data is None:
        return {"ok": False, "level": "unparsable", "findings": [
            {"path": "$", "message": "回包里没有可解析的 JSON 对象"}], "data": None,
            "reason": "unparsable"}
    return accept(data, schema, on_invalid=on_invalid, validator=validator)