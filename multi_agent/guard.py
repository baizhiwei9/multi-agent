"""防偷懒：机械约束层（钩子 + 验证器 + 目标锚）。

为什么需要它
------------
模型会"少做一点再估一下"——这不是幻觉，是主动选择的趋简策略：多步任务里
省略步骤、只采一部分样本、用估算替代全量。提示词劝不住，因为它只是换了个
更省 token 的解法；能拦住它的只有**机器可判的验收**：

- 条数、去重后条数、必填字段、来源凭证，全部由代码数，**不看模型自述**；
- 判不过按 `on_fail` 分派：`fail` 收口 / `reflow` 打回上游 / `retry` 重跑本步；
- 分母（目标条数）在 run 启动时固定，写进 `Goal` 后只读，模型无权修改。

三条纪律
--------
1. **验收依据与生成依据分离**：验证器不读模型写的总结，只读结构化结果。
   让同一个模型拿同一份上下文自评，它只会说"看起来没问题"。
2. **分母不许模型改**：`target_count` 由调用方给定；模型自行把 10 改成 6
   然后宣称 100% 完成，是最常见的一种假通过。
3. **判不了就失败，不猜**：取不到列表、缺来源凭证、字段不全，一律给出
   `missing` / `forged` 而不是"大概没问题"。

钩子点位（对齐 LangChain middleware 的六个点）
---------------------------------------------
| 点位 | 时机 | 能做什么 |
|---|---|---|
| `before_step` | 派发前 | 注入目标、约束、幂等键 |
| `after_step` | 结果落库前 | 拿 (step, result) 判 |
| `on_result` | 结果级判定 | 挂自定义验证器，返回 verdict 或 None |
| `on_verdict` | 判定出结论后 | 打点、告警、写 run 状态 |

三层用法
--------
1. **流水线声明（零代码，推荐）**：步骤里写 `guard`，协调者自动执行。

       {"name": "collect", "capability": "S", "action": "fetch",
        "guard": {"path": "records", "min": 1000, "unique_by": "id",
                  "required": ["id", "amount"],
                  "sources": ["tool_call_id"],
                  "on_fail": "reflow", "max_retries": 1}}

   简写：`"guard": "nonempty"` / `"complete"` / `"strict"`（见 `PRESETS`）。

2. **Agent 内部收集（模型自己调工具时）**：

       goal = Goal(target_count=1000, dedup_key="id",
                   required_fields=("id", "amount"))
       col = Collector(goal)
       for row in fetched:
           col.add(row, tool_call_id=call_id, response_hash=sha)
       col.assert_complete()      # 不够就抛 GuardFailed，任务失败，不静默降级

3. **自定义验证器**：

       HOOKS.on("on_result", lambda result, spec, ctx: None)   # 返回 dict 即判定

与既有机制的关系
----------------
`coordinator._try_reflow` 负责"打回上游重做、轮次封顶"；本模块只负责**判定**，
判定结果按 `on_fail` 交给 reflow 还是 fail 由协调者决定——两者不重复实现。
`plan_graph` 运用于"计划是否可判定"，本模块运用于"执行是否做完"，前者验图，
后者验数。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

#: 判定结果。`pass` 通过；其余四种对应四类"偷懒"：
#: - missing   压根没产出（空结果 / 取不到列表）
#: - incomplete 做了但不够（条数不足、缺字段）
#: - forged    看起来够，但是伪造/重复充数（无来源凭证、同一条重复 N 次）
#: - drift     结果偏离目标（命中禁止事项、用估算替代实采）
VERDICTS = ("pass", "missing", "incomplete", "forged", "drift")

#: 判词 → (原则, 为什么)。原则口径引自 pstack 的四个 principle skill
#: （prove-it-works / explain-the-number / test-behavior-not-implementation /
#:  encode-lessons-in-structure，cursor/plugins, MIT）。
#: 这里只做翻译，不改判定：每个判词到底靠哪条原则卡住，写成表就不会每轮重编。
PRINCIPLE_OF: Dict[str, Tuple[str, str]] = {
    "missing": ("prove-it-works", "空结果就是没做，不能拿“大概没问题”当过"),
    "incomplete": ("prove-it-works", "分母固定；少做就是不够，估算不能算完成"),
    "forged": ("explain-the-number", "数字必须有来源凭证；无凭证/重复充数就是伪造"),
    "drift": ("test-behavior-not-implementation", "验收看可观察结果，不看模型自述"),
    "pass": ("encode-lessons-in-structure", "过了就把规则写成检查，不只留在提示词里"),
}


def explain(verdict: str) -> Dict[str, str]:
    """判词 → 对应原则与一句话理由；未知判词返回空（不猜）。"""
    item = PRINCIPLE_OF.get(str(verdict))
    if not item:
        return {}
    return {"verdict": str(verdict), "principle": item[0], "why": item[1]}

#: 结果里放列表的常见字段，按顺序找（`path` 未指定时）
ITEM_KEYS = ("records", "items", "rows", "data", "results", "list")

#: 出现即视为"用估算替代实采"的词
ESTIMATE_WORDS = ("估算", "估计", "大概", "约等于", "抽样推断", "按比例推算",
                  "以此类推", "approximately", "estimated")

#: 钩子点位
POINTS = ("before_step", "after_step", "on_result", "on_verdict")

#: 预设：写 `"guard": "strict"` 即可用
PRESETS: Dict[str, Dict[str, Any]] = {
    # 结果必须有内容（最省事的兜底）
    "nonempty": {"min": 1},
    # 必须有内容 + 每条带来源凭证
    "complete": {"min": 1, "sources": ["tool_call_id"]},
    # 全量：条数、去重键、必填字段、双凭证、禁估算词
    "strict": {"min": 1, "unique_by": "id",
               "sources": ["tool_call_id", "response_hash"],
               "forbid_estimate": True},
}


class GuardFailed(Exception):
    """`Collector.assert_complete()` 判不过时抛出。

    `verdict` 是结构化判定结果，便于上层区分"没做完"与"伪造"：
    前者可回流补采，后者应直接失败并报人工。
    """

    def __init__(self, verdict: Dict[str, Any]):
        self.verdict = verdict
        super().__init__(str(verdict.get("message") or "guard 判定不通过"))

    @property
    def code(self) -> str:
        return str(self.verdict.get("verdict") or "")


# ───────────────────────────────────────────── 结果取值
def lookup(obj: Any, path: str) -> Any:
    """按 `a.b.0.c` 取值；取不到返回 None（不抛）。"""
    cur = obj
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
        if cur is None:
            return None
    return cur


def items_of(result: Any, path: Optional[str] = None) -> Optional[List[Any]]:
    """把结果里的列表取出来；取不到返回 None（与"空列表"区分开）。"""
    if path:
        value = lookup(result, path)
        return list(value) if isinstance(value, (list, tuple)) else None
    if isinstance(result, (list, tuple)):
        return list(result)
    if isinstance(result, dict):
        for key in ITEM_KEYS:
            value = result.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
    return None


def _text_of(result: Any, limit: int = 20000) -> str:
    if isinstance(result, str):
        return result[:limit]
    try:
        return json.dumps(result, ensure_ascii=False)[:limit]
    except Exception:  # noqa: BLE001
        return str(result)[:limit]


def _num(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


# ───────────────────────────────────────────── 判定结果构造
def _pass(**detail: Any) -> Dict[str, Any]:
    return {"ok": True, "verdict": "pass", "code": None,
            "message": "通过", "detail": detail}


def _fail(code: str, message: str, **detail: Any) -> Dict[str, Any]:
    return {"ok": False, "verdict": code, "code": code,
            "message": message, "detail": detail}


# ───────────────────────────────────────────── 单个校验
#: 从运行参数里推断"要几条"的键（第一个能转成正整数的生效）。
#: 故意不含 `limit` / `size` / `page`——这三个常常是"最多返回几条"或分页大小，
#: 当成分母会把合法结果判成不足。
TARGET_KEYS = ("target_count", "target", "expected_count", "expected",
               "want", "want_count", "count", "total", "n")


def target_count_of(params: Optional[Dict[str, Any]]) -> Optional[int]:
    """从步骤参数里推断目标条数；推不出返回 None（不猜）。"""
    for key in TARGET_KEYS:
        n = _num((params or {}).get(key))
        if n is not None and n > 0:
            return n
    return None


def _null_result(result: Any) -> Optional[str]:
    """判"什么都没做"：None / 空串。

    空容器（`{}` / `[]`）**不算**——`{"records": []}` 可能是合法的"今天没有事件"，
    武断判失败会把正常流水线打挂。要判空列表，得给出分母（`min`）。
    """
    if result is None:
        return "结果为空（None）——这一步什么都没产出"
    if isinstance(result, str) and not result.strip():
        return "结果为空字符串——这一步什么都没产出"
    return None


def _check_shape(result: Any, spec: Dict[str, Any]) -> Tuple[Optional[List], Optional[Dict]]:
    """取列表；空/取不到统一给 missing。"""
    items = items_of(result, spec.get("path"))
    if items is None:
        return None, _fail("missing",
                           f"取不到列表（path={spec.get('path') or '自动'}，"
                           f"结果类型 {type(result).__name__}）")
    if not items:
        return None, _fail("missing", "结果为空（0 条）")
    return items, None


def _check_min(items: List[Any], spec: Dict[str, Any]) -> Optional[Dict]:
    want = _num(spec.get("min"))
    if want is None:
        want = _num(spec.get("target"))
    if want is None:
        return None
    got = len(items)
    if got < want:
        return _fail("incomplete", f"条数不足：{got} < {want}",
                     got=got, target=want, short=want - got)
    return None


def _check_unique(items: List[Any], spec: Dict[str, Any]) -> Optional[Dict]:
    key = str(spec.get("unique_by") or "").strip()
    if not key:
        return None
    missing = [i for i, it in enumerate(items)
               if not isinstance(it, dict) or it.get(key) in (None, "")]
    if missing:
        return _fail("forged", f"有 {len(missing)} 条缺去重键 {key!r}，无法证明是不同条目",
                     key=key, missing_index=missing[:20])
    seen: Dict[str, int] = {}
    dup: Dict[str, int] = {}
    for it in items:
        k = str(it[key])
        if k in seen:
            dup[k] = dup.get(k, 1) + 1
        else:
            seen[k] = 1
    if dup:
        return _fail("forged",
                     f"重复充数：{len(seen)} 个不同 {key} 撑起 {len(items)} 条",
                     key=key, unique=len(seen), total=len(items),
                     duplicates=dict(list(dup.items())[:20]))
    want = _num(spec.get("min"))
    if want is not None and len(seen) < want:
        return _fail("incomplete", f"去重后条数不足：{len(seen)} < {want}",
                     unique=len(seen), target=want)
    return None


def _check_required(items: List[Any], spec: Dict[str, Any]) -> Optional[Dict]:
    required = [str(f) for f in (spec.get("required") or []) if str(f)]
    if not required:
        return None
    bad: List[Dict[str, Any]] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            bad.append({"index": i, "missing": list(required)})
            continue
        lack = [f for f in required if it.get(f) in (None, "")]
        if lack:
            bad.append({"index": i, "missing": lack})
    if bad:
        return _fail("incomplete",
                     f"有 {len(bad)} 条缺必填字段（{', '.join(required)}）",
                     required=required, samples=bad[:20])
    return None


def _check_required_keys(result: Any, spec: Dict[str, Any]) -> Optional[Dict]:
    """检查对象（或对象映射里的每个节点）是否**显式给出这些 key**。

    只查 key 是否存在，不查值；「未获取」/null 也算已回应。这样既不会拿
    「模型不知道」逼它编数，也不会让字段静默消失。
    """
    path = str(spec.get("path") or "").strip()
    target = lookup(result, path) if path else result
    if not isinstance(target, dict):
        return _fail("missing", f"路径 {path or '(root)'} 不是对象，无法检查必备字段",
                     path=path)
    raw_required = spec.get("required") or []
    if isinstance(raw_required, str):
        # "company_shares" 会被逐字符拆开，报错也变成单字符列表；直接给出可读错误
        return _fail("missing", "required 必须是数组，不能传字符串", path=path)
    required = [str(k) for k in raw_required if str(k)]
    if not required:
        return None
    if spec.get("each"):
        nodes = {k: v for k, v in target.items()
                 if k not in ("as_of", "source", "_synthetic", "_note")}
        # 非 dict 节点（null / "未获取"）不能静默跳过：写个字符串就能逃过 key 检查
        non_dict = [k for k, v in nodes.items() if not isinstance(v, dict)]
        nodes = {k: v for k, v in nodes.items() if isinstance(v, dict)}
        if not nodes and not non_dict:
            return _fail("missing", "映射里没有节点对象，无法检查必备字段", path=path)
        bad = [{"node": k, "missing": list(required)} for k in non_dict]
        bad += [{"node": k, "missing": [f for f in required if f not in v]}
                for k, v in nodes.items() if any(f not in v for f in required)]
        if bad:
            return _fail("incomplete",
                         f"有 {len(bad)} 个节点缺必备字段（{', '.join(required)}）",
                         path=path, required=required, samples=bad[:20])
        return None
    lack = [f for f in required if f not in target]
    if lack:
        return _fail("incomplete", f"对象缺必备字段（{', '.join(lack)}）",
                     path=path, required=required, missing=lack)
    return None


def _check_value(result: Any, spec: Dict[str, Any]) -> Optional[Dict]:
    path = str(spec.get("path") or "").strip()
    if not path:
        return _fail("missing", "value 校验必须给 path", path="")
    actual = lookup(result, path)
    if actual is None:
        return _fail("missing", f"路径 {path} 没有值", path=path)
    if "equals" in spec:
        expected = spec.get("equals")
        # bool 用类型严格比较：1 == True 会让 {"ok": 1} 冒充 ok=true
        if isinstance(expected, bool):
            ok = isinstance(actual, bool) and actual is expected
        else:
            ok = actual == expected
        if not ok:
            return _fail("drift", f"{path} 不等于 {expected!r}（实际 {actual!r}）",
                         path=path, expected=expected, actual=actual)
    return None


def _check_sources(items: List[Any], spec: Dict[str, Any]) -> Optional[Dict]:
    sources = [str(f) for f in (spec.get("sources") or []) if str(f)]
    if not sources:
        return None
    bad = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            bad.append({"index": i, "missing": list(sources)})
            continue
        lack = [f for f in sources if it.get(f) in (None, "")]
        if lack:
            bad.append({"index": i, "missing": lack})
    if bad:
        return _fail("forged",
                     f"有 {len(bad)} 条没有来源凭证（{', '.join(sources)}），"
                     f"无法证明是取回来的而不是编的",
                     sources=sources, samples=bad[:20])
    return None


def _check_forbid(result: Any, spec: Dict[str, Any]) -> Optional[Dict]:
    words = [str(w) for w in (spec.get("forbid") or []) if str(w)]
    if not words:
        return None
    text = _text_of(result)
    hit = [w for w in words if w in text]
    if hit:
        return _fail("drift", f"结果含禁止内容：{'、'.join(hit)}", hits=hit)
    return None


def _check_estimate(result: Any, spec: Dict[str, Any]) -> Optional[Dict]:
    if not spec.get("forbid_estimate"):
        return None
    text = _text_of(result)
    hit = [w for w in ESTIMATE_WORDS if w in text]
    if hit:
        return _fail("drift",
                     f"结果含估算词（{'、'.join(hit)}）——用估算替代实采不接受",
                     hits=hit)
    return None


def _check_call_count(result: Any, spec: Dict[str, Any]) -> Optional[Dict]:
    """调用次数核查：声明了 calls/expected_calls 时，实际调用次数不许少于它。"""
    want = _num(spec.get("expected_calls"))
    if want is None:
        return None
    got = _num(lookup(result, str(spec.get("calls_path") or "calls")))
    if got is None:
        return _fail("forged", "结果未附调用次数（calls），无法证明真的调了这么多次")
    if got < want:
        return _fail("incomplete", f"调用次数不足：{got} < {want}",
                     calls=got, target=want)
    return None


# ───────────────────────────────────────────── spec 归一化
def normalize(spec: Any) -> Dict[str, Any]:
    """把 `"strict"` / `{"preset": ...}` / 简写 dict 归一成完整 spec。"""
    if spec is None:
        return {}
    if isinstance(spec, str):
        spec = {"preset": spec}
    if not isinstance(spec, dict):
        return {}
    out = dict(spec)
    preset = out.pop("preset", None)
    if preset:
        base = dict(PRESETS.get(str(preset)) or {})
        base.update({k: v for k, v in out.items() if v is not None})
        out = base
    return out


def _checks_of(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    if isinstance(spec.get("checks"), list):
        return [c for c in spec["checks"] if isinstance(c, dict)]
    return []


_SHAPE_KEYS = ("path", "min", "target", "unique_by", "required", "sources")


def _shape_requested(spec: Dict[str, Any]) -> bool:
    """只有真的声明了列表形状约束时才要求结果是列表。

    `require_nonempty` / `forbid_estimate` 对字符串、数字等标量结果同样有效；
    不能因为没取到列表就把正常标量步骤误判成 missing。
    """
    return any(key in spec for key in _SHAPE_KEYS)


def evaluate(result: Any, spec: Any = None) -> Dict[str, Any]:
    """跑一遍验证器，返回 `{ok, verdict, code, message, findings}`。

    `spec` 支持简写（`min`/`unique_by`/`required`/`sources`/`forbid`/
    `forbid_estimate`/`expected_calls`/`require_nonempty`）或显式 `checks: [...]`。
    多个检查全过才算过；不过时 `findings` 带全部问题，不只第一条。
    """
    spec = normalize(spec)
    findings: List[Dict[str, Any]] = []

    # 默认闸门的第一课：**没产出**。返回 None / 空串等于什么都没做，
    # 这是唯一不需要分母就能判的一类，也是"模型悄悄跳过一步"最常见的形态。
    if spec.get("require_nonempty"):
        empty = _null_result(result)
        if empty:
            findings.append(_fail("missing", empty))

    explicit = _checks_of(spec)
    if explicit:
        for chk in explicit:
            kind = str(chk.get("type") or "")
            sub = dict(spec)
            sub.update(chk)
            if kind in ("min_items", "count"):
                items, bad = _check_shape(result, sub)
                findings.extend(x for x in (bad,) if x)
                if items is not None:
                    findings.extend(x for x in (_check_min(items, sub),
                                                _check_unique(items, sub)) if x)
            elif kind == "required_fields":
                items, bad = _check_shape(result, sub)
                findings.extend(x for x in (bad,) if x)
                if items is not None:
                    findings.extend(x for x in (_check_required(items, sub),) if x)
            elif kind == "required_keys":
                findings.extend(x for x in (_check_required_keys(result, sub),) if x)
            elif kind == "value":
                findings.extend(x for x in (_check_value(result, sub),) if x)
            elif kind == "sources":
                items, bad = _check_shape(result, sub)
                findings.extend(x for x in (bad,) if x)
                if items is not None:
                    findings.extend(x for x in (_check_sources(items, sub),) if x)
            elif kind == "forbid":
                findings.extend(x for x in (_check_forbid(result, sub),) if x)
            elif kind == "estimate":
                findings.extend(x for x in (_check_estimate(result, sub),) if x)
            elif kind == "calls":
                findings.extend(x for x in (_check_call_count(result, sub),) if x)
            else:
                findings.append(_fail("missing", f"未知检查类型 {kind!r}"))
    else:
        if _shape_requested(spec):
            items, bad = _check_shape(result, spec)
            findings.extend(x for x in (bad,) if x)
            if items is not None:
                findings.extend(x for x in (_check_min(items, spec),
                                            _check_unique(items, spec),
                                            _check_required(items, spec),
                                            _check_sources(items, spec)) if x)
        findings.extend(x for x in (_check_forbid(result, spec),
                                    _check_estimate(result, spec),
                                    _check_call_count(result, spec)) if x)

    if not findings:
        out = _pass(checks=len(explicit) or 1)
        out["principle"] = explain("pass")
        return out
    first = findings[0]
    return {"ok": False, "verdict": first["verdict"], "code": first.get("code"),
            "message": first["message"], "detail": first.get("detail") or {},
            "findings": findings, "principle": explain(str(first["verdict"]))}


# ───────────────────────────────────────────── 钩子总线
class Hooks:
    """钩子注册表。线程安全，按点位顺序执行，任一钩子返回 dict 即视为判定。"""

    def __init__(self) -> None:
        self._h: Dict[str, List[Callable[..., Any]]] = {p: [] for p in POINTS}
        self._lock = threading.RLock()

    def on(self, point: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        if point not in self._h:
            raise ValueError(f"未知钩子点位 {point!r}，可选 {POINTS}")
        with self._lock:
            self._h[point].append(fn)
        return fn

    def off(self, point: str, fn: Callable[..., Any]) -> None:
        with self._lock:
            if fn in self._h.get(point, []):
                self._h[point].remove(fn)

    def clear(self, point: Optional[str] = None) -> None:
        with self._lock:
            for p in ([point] if point else POINTS):
                self._h[p] = []

    def run(self, point: str, *args: Any, **kwargs: Any) -> List[Any]:
        with self._lock:
            fns = list(self._h.get(point, []))
        out = []
        for fn in fns:
            try:
                out.append(fn(*args, **kwargs))
            except Exception as e:  # noqa: BLE001 - 钩子自己的错误不拖垮流水线
                out.append({"ok": False, "verdict": "missing",
                            "message": f"钩子异常 {getattr(fn, '__name__', fn)}: {e}"})
        return out

    def has(self, point: str) -> bool:
        return bool(self._h.get(point))


HOOKS = Hooks()


# ───────────────────────────────────────────── 目标锚
@dataclass(frozen=True)
class Goal:
    """run 级目标，创建后只读——分母不许模型改。

    `target_count` 由调用方给定；`dedup_key` / `required_fields` /
    `source_fields` / `forbidden` 同理。模型能决定"怎么做"，不能决定"做到什么程度"。
    """

    target_count: int
    dedup_key: str = "id"
    required_fields: Tuple[str, ...] = ()
    source_fields: Tuple[str, ...] = ("tool_call_id",)
    forbidden: Tuple[str, ...] = ()
    path: str = "records"

    def __post_init__(self) -> None:
        if isinstance(self.target_count, bool) or not isinstance(self.target_count, int):
            raise ValueError("target_count 必须是整数")
        if self.target_count <= 0:
            raise ValueError("target_count 必须大于 0")

    def spec(self) -> Dict[str, Any]:
        return {"path": self.path, "min": self.target_count,
                "unique_by": self.dedup_key,
                "required": list(self.required_fields),
                "sources": list(self.source_fields),
                "forbid": list(self.forbidden)}


# ───────────────────────────────────────────── Agent 侧收集器
class Collector:
    """模型自己调工具时用它收数：写入即去重，`assert_complete()` 判够不够。

    典型用法（handler 里）::

        goal = Goal(target_count=1000, required_fields=("id", "amount"))
        col = Collector(goal)
        for row, call in fetch(...):
            col.add(row, tool_call_id=call.id, response_hash=call.sha)
        col.assert_complete()      # 不够就抛，任务失败而不是"估一个"

    重复 `add` 同一个 `dedup_key` 会覆盖而不是追加——重试不会把 6 条变成 12 条。
    """

    def __init__(self, goal: Goal):
        self.goal = goal
        self._by_key: Dict[str, Dict[str, Any]] = {}
        self._calls: List[Dict[str, Any]] = []
        self._lock = threading.RLock()

    @property
    def records(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._by_key.values())

    def add(self, record: Dict[str, Any], *, tool_call_id: str = "",
            response_hash: str = "", **meta: Any) -> Dict[str, Any]:
        if not isinstance(record, dict):
            raise ValueError("record 必须是对象")
        key = record.get(self.goal.dedup_key)
        if key in (None, ""):
            raise ValueError(f"record 缺去重键 {self.goal.dedup_key!r}")
        item = dict(record)
        item.update({k: v for k, v in meta.items() if v is not None})
        if tool_call_id:
            item["tool_call_id"] = tool_call_id
        if response_hash:
            item["response_hash"] = response_hash
        with self._lock:
            self._by_key[str(key)] = item
        return item

    def note_call(self, name: str, *, args: Any = None, returned: int = 0) -> None:
        """记录一次真实工具调用（过程层证据），用于核对"声称查了"与"真调了"。"""
        with self._lock:
            self._calls.append({"name": name, "args": args, "returned": int(returned)})

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {"records": list(self._by_key.values()),
                    "calls": len(self._calls)}

    def verdict(self) -> Dict[str, Any]:
        return evaluate(self.snapshot(), self.goal.spec())

    def assert_complete(self) -> Dict[str, Any]:
        v = self.verdict()
        if not v.get("ok"):
            raise GuardFailed(v)
        return v

    def missing(self) -> int:
        return max(0, self.goal.target_count - len(self._by_key))


def sha256_of(value: Any) -> str:
    """给一条结果算响应哈希，作为"这条真是取回来的"的凭证。"""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001
            text = str(value)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]


# ───────────────────────────────────────────── 协调者侧入口
class Guard:
    """步骤结果的判定入口：**默认对所有步骤生效**，写 `guard: false` 才关。

    三档模式（`mode`）：

    | 模式 | 触发 | 判什么 |
    | --- | --- | --- |
    | `off` | 步骤 `"guard": false` / `"off"`，或环境 `MULTI_AGENT_GUARD=off` | 不判 |
    | `auto`（默认） | 其余情况 | 结果不能是 None/空串；能从参数推断出目标条数时按条数判 |
    | `strict` | 环境 `MULTI_AGENT_GUARD=strict` | auto + 有列表就不许空 + 禁估算词 |

    显式声明（`"guard": {...}` 或预设名）优先于 auto——声明了就按声明判。
    """

    def __init__(self, hooks: Optional[Hooks] = None):
        self.hooks = hooks if hooks is not None else HOOKS

    def mode(self, step: Optional[Dict[str, Any]] = None) -> str:
        """解析生效模式：步骤声明 > 环境变量 > auto。"""
        raw = (step or {}).get("guard") if isinstance(step, dict) else None
        if raw is False:
            return "off"
        if isinstance(raw, str) and raw.strip().lower() in \
                ("off", "false", "none", "0", "no"):
            return "off"
        if isinstance(raw, dict) and raw.get("enabled") is False:
            return "off"
        env = str(os.environ.get("MULTI_AGENT_GUARD") or "auto").strip().lower()
        if env in ("off", "false", "none", "0", "no"):
            return "off"
        if env in ("strict", "1", "true", "on"):
            return "strict"
        return "auto"

    def enabled(self, step: Optional[Dict[str, Any]] = None) -> bool:
        return self.mode(step) != "off"

    def auto_spec(self, step: Dict[str, Any], result: Any,
                  params: Optional[Dict[str, Any]] = None,
                  mode: str = "auto") -> Dict[str, Any]:
        """零声明时的默认闸门：只在**判得了**的时候判，不乱判。

        判得了 = 结果里有列表 + 参数里有目标条数。这是"要 1000 条只做 300 条"
        唯一能机械判定的形态；判不了（写入类步骤返回 null、空新闻日返回空列表）
        一律放行——武断判失败会把正常流水线打挂。

        `strict` 模式才额外要求"结果非空 + 有列表就不许空 + 禁估算词"。
        """
        spec: Dict[str, Any] = {}
        target = target_count_of(params)
        if target and items_of(result, None) is not None:
            spec["min"] = target
        if mode == "strict":
            spec["require_nonempty"] = True
            if items_of(result, None) is not None:
                spec["min"] = max(int(spec.get("min") or 0), 1)
            spec["forbid_estimate"] = True
        return spec

    def check(self, step: Dict[str, Any], result: Any,
              ctx: Optional[Dict[str, Any]] = None,
              params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        mode = self.mode(step)
        if mode == "off":
            return None
        raw = (step or {}).get("guard")
        if raw is None or raw is True:
            spec = self.auto_spec(step, result, params, mode)
        else:
            spec = raw
        if not spec:
            # auto 判不了（没列表、也没分母）：不判、不留字段，避免凭空造失败
            return None
        verdict = evaluate(result, spec)
        detail = dict(verdict.get("detail") or {})
        detail.setdefault("step", (step or {}).get("name"))
        detail.setdefault("spec", normalize(spec))
        verdict["detail"] = detail

        # 自定义验证器：任一返回 dict 即并入判定
        for extra in self.hooks.run("on_result", result, spec, ctx or {}):
            if isinstance(extra, dict):
                verdict.setdefault("findings", []).append(extra)
                if not extra.get("ok", True) and verdict.get("ok"):
                    verdict.update({"ok": False,
                                    "verdict": extra.get("verdict") or "incomplete",
                                    "code": extra.get("code"),
                                    "message": extra.get("message") or "自定义校验不通过"})

        self.hooks.run("on_verdict", verdict, step, ctx or {})
        return verdict


GUARD = Guard()
