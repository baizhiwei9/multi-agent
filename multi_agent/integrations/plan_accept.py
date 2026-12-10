"""执行期验收（plan_accept）：拿**冻结契约**的判据，对实际产物逐条判定。

和 `plan_audit` 的分工
---------------------
    plan_audit  派单前：这份草图能不能做、验收标准能不能机器判（不接触产物）
    plan_accept 执行后：产物到底过没过那几条判据（只对照契约，不补定义、不改标准）

判定只有四态，没有第五种
------------------------
    PASS            判据跑完，通过，且置信度达标
    FAIL            判据跑完，不通过
    LOW_CONFIDENCE  判据能跑但置信度不够——**这就是"告诉你我怀疑了"**
    UNJUDGEABLE     判据跑不起来：没有该检查的实现、缺产物、缺基准、评分没给分

两条铁律：
  · **没有实现的 check 一律 UNJUDGEABLE，不许假通过**。契约里写了 `spec_check`
    而本模块没实现它，那就明说判不了，而不是当通过。
  · 被 Supervisor 覆盖派单的子任务（`known_risk`），验收置信度**封顶**为审计原值
    （`confidence_cap`）——争议没被解决，只是被越过。

零 token：断言/比对是程序判定；评分型判据的分数由调用方（模型或规则）经
`scores` 传入，本模块**不打分**，只按阈值与置信度判。
"""
from __future__ import annotations

import ast
import operator
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .fulltext import OFFICIAL_DOMAINS as _FULLTEXT_DOMAINS
from .fulltext import host_in_domains as _host_in_domains
from .fulltext import url_host as _url_host
from . import fulltext as _fulltext

VERDICTS = ("PASS", "FAIL", "LOW_CONFIDENCE", "UNJUDGEABLE")

#: 元信息键不算业务字段
_META_KEYS = {"as_of", "source", "missing", "_note", "_synthetic", "note"}


def _verdict(status: str, evidence: Optional[Dict[str, Any]] = None,
             confidence: Optional[float] = None) -> Dict[str, Any]:
    return {"status": status, "evidence": evidence or {}, "confidence": confidence}


def _field_keys(fields: Any) -> List[str]:
    out: List[str] = []
    for f in fields or []:
        if isinstance(f, dict):
            key = f.get("key") or f.get("name")
            if key:
                out.append(str(key))
        elif isinstance(f, str):
            out.append(f)
    return out


def _disclosed_missing(missing: Any) -> set:
    """missing 可能是 {node: [field]} 或 [field]——两种都认。"""
    if isinstance(missing, dict):
        return {str(k) for keys in missing.values() if isinstance(keys, (list, tuple, set))
                for k in keys}
    if isinstance(missing, (list, tuple, set)):
        return {str(k) for k in missing}
    return set()


# ───────────────────────────────────────────────────────────── 内置检查
def check_fields_contract(artifact: Dict[str, Any], crit: Dict[str, Any],
                          item: Dict[str, Any]) -> Dict[str, Any]:
    """契约字段：填了算数；没填但进了 missing（写「未获取」）也算数；**既没填也没披露 = FAIL**。

    这条是「不许编造」的机器形态：缺数据不判失败，瞒着缺数据才判失败。
    """
    required = _field_keys(item.get("fields"))
    if not required:
        return _verdict("UNJUDGEABLE", {"reason": "契约没有 fields，无从比对"})
    facts = artifact.get("facts")
    if not isinstance(facts, dict):
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 facts 对象"})
    present = {k for node, fields in facts.items()
               if node not in _META_KEYS and isinstance(fields, dict)
               for k, v in fields.items() if v not in (None, "", [])}
    disclosed = _disclosed_missing(artifact.get("missing"))
    absent = [k for k in required if k not in present]
    undisclosed = [k for k in absent if k not in disclosed]
    evidence = {"required": len(required), "present": sorted(present & set(required)),
                "disclosed_missing": sorted(set(absent) & disclosed),
                "undisclosed": undisclosed}
    if undisclosed:
        return _verdict("FAIL", evidence)
    return _verdict("PASS", evidence)


def check_provenance_fields(artifact: Dict[str, Any], crit: Dict[str, Any],
                            item: Dict[str, Any]) -> Dict[str, Any]:
    """溯源字段：source 必须有值，degraded 必须是布尔；标了「未配模型」就必须 degraded。"""
    facts = artifact.get("facts") if isinstance(artifact.get("facts"), dict) else {}
    source = artifact.get("source") or facts.get("source")
    degraded = artifact.get("degraded")
    problems: List[str] = []
    if not source:
        problems.append("source 为空")
    if not isinstance(degraded, bool):
        problems.append("degraded 不是布尔（必须显式标注是否降级）")
    note = str(artifact.get("note") or "")
    if ("未配模型" in note or "未查证" in note) and degraded is not True:
        problems.append("标注了未配模型/未查证，却没有 degraded=True")
    evidence = {"source": source, "as_of": artifact.get("as_of") or facts.get("as_of"),
                "degraded": degraded, "problems": problems}
    return _verdict("FAIL" if problems else "PASS", evidence)


_ALLOWED_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                ast.Div: operator.truediv, ast.USub: operator.neg}
_CMP_OPS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
            ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}


def _eval_expr(node: ast.AST, values: Dict[str, float]) -> float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id not in values:
            raise KeyError(node.id)
        return float(values[node.id])
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_OPS:
        return _ALLOWED_OPS[type(node.op)](_eval_expr(node.operand, values))
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_OPS:
        return _ALLOWED_OPS[type(node.op)](_eval_expr(node.left, values),
                                           _eval_expr(node.right, values))
    raise ValueError("表达式含不支持的语法")


def check_identity(artifact: Dict[str, Any], crit: Dict[str, Any],
                   item: Dict[str, Any]) -> Dict[str, Any]:
    """勾稽恒等式：白名单 AST 求值（不用 eval），容差默认 1e-6 相对。"""
    expr = str(crit.get("expr") or "")
    if not expr:
        return _verdict("UNJUDGEABLE", {"reason": "没有 expr"})
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        return _verdict("UNJUDGEABLE", {"reason": f"expr 解析失败：{exc}"})
    if not isinstance(tree.body, ast.Compare) or len(tree.body.ops) != 1 \
            or type(tree.body.ops[0]) not in _CMP_OPS:
        return _verdict("UNJUDGEABLE", {"reason": "expr 必须是单个比较式，如 a==b+c"})
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    values: Dict[str, float] = {}
    for name in sorted(names):
        value = artifact.get(name)
        if not isinstance(value, (int, float)):
            return _verdict("UNJUDGEABLE", {"reason": f"产物缺少数值字段 {name}"})
        values[name] = float(value)
    try:
        left = _eval_expr(tree.body.left, values)
        right = _eval_expr(tree.body.comparators[0], values)
    except (ValueError, KeyError, ZeroDivisionError) as exc:
        return _verdict("UNJUDGEABLE", {"reason": str(exc)})
    tol = crit.get("tolerance")
    tol = float(tol) if isinstance(tol, (int, float)) else 1e-6
    diff = abs(left - right)
    ok = diff <= tol * max(1.0, abs(left), abs(right))
    return _verdict("PASS" if ok else "FAIL",
                    {"expr": expr, "left": left, "right": right, "diff": diff,
                     "tolerance": tol})


def check_unit_magnitude(artifact: Dict[str, Any], crit: Dict[str, Any],
                         item: Dict[str, Any]) -> Dict[str, Any]:
    from .audit_profiles import _MAGNITUDE, _UNIT_FACTORS  # 与末端审计同源，不另抄表

    unit = str(artifact.get("unit") or (item.get("inputs") or {}).get("unit") or "").strip()
    if unit not in _UNIT_FACTORS:
        return _verdict("UNJUDGEABLE", {"reason": f"单位未知或缺失：{unit or '(空)'}"})
    numbers = [float(v) for v in artifact.values() if isinstance(v, (int, float))]
    if not numbers:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有数值"})
    lo, hi = _MAGNITUDE.get(unit, (0.0, float("inf")))
    bad = [v for v in numbers if not (lo <= abs(v) <= hi)]
    return _verdict("FAIL" if bad else "PASS",
                    {"unit": unit, "range": [lo, hi], "out_of_range": bad})


def check_min_citations(artifact: Dict[str, Any], crit: Dict[str, Any],
                        item: Dict[str, Any]) -> Dict[str, Any]:
    cites = artifact.get("citations") or artifact.get("references")
    if not isinstance(cites, (list, tuple)):
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 citations/references 列表"})
    need = crit.get("min") if isinstance(crit.get("min"), (int, float)) else 2
    return _verdict("PASS" if len(cites) >= need else "FAIL",
                    {"citations": len(cites), "min": need})


def check_dedup(artifact: Dict[str, Any], crit: Dict[str, Any],
                item: Dict[str, Any]) -> Dict[str, Any]:
    rows = artifact.get("items") or artifact.get("names")
    if not isinstance(rows, (list, tuple)) or not rows:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 items 名单"})
    seen: Dict[str, Any] = {}
    dup: List[str] = []
    for row in rows:
        if not isinstance(row, dict):
            return _verdict("UNJUDGEABLE", {"reason": "名单项不是对象，无法按组去重"})
        group = str(row.get("group") or row.get("category") or "")
        name = str(row.get("name") or row.get("code") or "")
        if not group:
            return _verdict("UNJUDGEABLE", {"reason": "名单项缺 group/category，无法判同类"})
        if group in seen:
            dup.append(f"{group}: {seen[group]} / {name}")
        else:
            seen[group] = name
    return _verdict("FAIL" if dup else "PASS", {"groups": len(seen), "duplicates": dup})


def check_tradable(artifact: Dict[str, Any], crit: Dict[str, Any],
                   item: Dict[str, Any]) -> Dict[str, Any]:
    rows = artifact.get("items")
    if not isinstance(rows, (list, tuple)) or not rows:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 items 名单"})
    flags = [row.get("tradable") for row in rows if isinstance(row, dict)]
    if any(not isinstance(f, bool) for f in flags) or not flags:
        return _verdict("UNJUDGEABLE", {"reason": "名单项缺布尔 tradable 标志"})
    bad = [str(row.get("name") or row.get("code")) for row in rows
           if isinstance(row, dict) and row.get("tradable") is False]
    return _verdict("FAIL" if bad else "PASS", {"untradable": bad})


def _walk_numbers(obj: Any, out: Optional[List[Tuple[str, float]]] = None) -> List[Tuple[str, float]]:
    out = out if out is not None else []
    if isinstance(obj, dict):
        for k, v in obj.items():
            # 元数据里的数字（转述层级、置信度、版本号）不是业务数字，不能触发「必须有来源」
            if k in _META_KEYS or k in ("source_level", "confidence", "version", "expected_count"):
                continue
            _walk_numbers(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _walk_numbers(v, out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out.append(("", float(obj)))
    return out


def _citations(artifact: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    cites = artifact.get("citations") or artifact.get("references")
    if not isinstance(cites, (list, tuple)):
        return None
    return [c for c in cites if isinstance(c, dict)]


def check_source_url_required(artifact: Dict[str, Any], crit: Dict[str, Any],
                              item: Dict[str, Any]) -> Dict[str, Any]:
    """数字/份额类陈述必须带 url + query：有数字却没来源 = FAIL，不是「判不了」。

    产物一个数字都没有时无需来源，直接 PASS；有数字就必须给出可核的链接与检索词，
    这样「新闻里的数从哪来」才有答案，而不是靠文风像不像。
    """
    numbers = _walk_numbers(artifact.get("facts")) + _walk_numbers(
        {k: v for k, v in artifact.items() if k not in ("facts", "citations", "references")})
    if not numbers:
        return _verdict("PASS", {"numbers": 0, "reason": "产物无数字，无需来源"})
    cites = _citations(artifact)
    if cites is None:
        return _verdict("FAIL", {"numbers": len(numbers),
                                 "reason": "产物有数字却没有 citations/references"})
    missing = [c for c in cites
               if not str(c.get("url") or "").startswith(("http://", "https://"))
               or not str(c.get("query") or "").strip()]
    return _verdict("FAIL" if missing else "PASS",
                    {"numbers": len(numbers), "citations": len(cites),
                     "incomplete": [{k: c.get(k) for k in ("url", "query")}
                                    for c in missing[:5]]})


def _parse_ts(value: Any) -> Optional[float]:
    import datetime as _dt

    text = str(value or "").strip()
    if not text:
        return None
    try:  # ISO 优先：带毫秒 / Z 后缀 / +08:00 都能吃
        parsed: Optional[_dt.datetime] = _dt.datetime.fromisoformat(
            text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%d", "%Y/%m/%d", "%Y-%m"):
            try:
                parsed = _dt.datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone(_dt.timedelta(hours=8)))
    return parsed.timestamp()


def check_freshness_window(artifact: Dict[str, Any], crit: Dict[str, Any],
                           item: Dict[str, Any]) -> Dict[str, Any]:
    """新闻时效：as_of 距今超过窗口判 FAIL；没有 as_of 就是判不了（不默认新鲜）。"""
    import time as _time

    as_of = artifact.get("as_of") or (artifact.get("facts") or {}).get("as_of")
    ts = _parse_ts(as_of)
    if ts is None:
        return _verdict("UNJUDGEABLE", {"reason": f"没有可解析的 as_of：{as_of!r}",
                                        "as_of": as_of})
    window = crit.get("window_days")
    window = float(window) if isinstance(window, (int, float)) else 1.0
    age_days = round((_time.time() - ts) / 86400.0, 2)
    ok = age_days <= window
    return _verdict("PASS" if ok else "FAIL",
                    {"as_of": as_of, "age_days": age_days, "window_days": window})


#: 事实段里不该出现的推断口吻（命中即判「把推断写成事实」）
_INFERENCE_WORDS = ("预计", "有望", "或将", "可能", "推测", "判断为", "我们认为", "should",
                    "likely", "expected to",
                    # 真实新闻里最常见的「把解读写成事实」：媒体/机构观点必须进 inference 段
                    "解读为", "解读称", "分析认为", "机构认为", "券商认为", "市场认为",
                    "有望迎来", "值得期待")


def check_fact_inference_split(artifact: Dict[str, Any], crit: Dict[str, Any],
                               item: Dict[str, Any]) -> Dict[str, Any]:
    """事实与推断必须分开：要么 facts/inference 两段，要么 claims 每项标 type。

    两种结构都没有 → 判不了（不知道它到底分没分）。facts 段出现推断口吻 → FAIL。
    """
    claims = artifact.get("claims")
    if isinstance(claims, (list, tuple)) and claims:
        bad = [str(c.get("id") or c.get("text"))[:40] for c in claims
               if isinstance(c, dict) and str(c.get("type") or "") not in ("fact", "inference")]
        return _verdict("FAIL" if bad else "PASS",
                        {"structure": "claims.type", "untyped": bad})
    facts = artifact.get("facts")
    has_inference = "inference" in artifact
    if not isinstance(facts, (dict, list)) or not has_inference:
        return _verdict("UNJUDGEABLE",
                        {"reason": "既没有 claims.type 标注，也没有 facts/inference 两段，"
                                   "无法判定事实与推断是否分开"})
    hits: List[str] = []
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts)
    for row in rows:
        for text in _fact_texts(row):
            if any(w in text for w in _INFERENCE_WORDS):
                hits.append(f"text: {text[:40]}")
    return _verdict("FAIL" if hits else "PASS",
                    {"structure": "facts/inference", "inference_phrasing_in_facts": hits[:5]})


def _event_days(value: Any) -> set:
    """从一个日期串/文本里抽出所有「月-日」：既认 2026-12-07 / 2026/12/07 / 2026年12月7日，
    也认裸的 12月7日。真实任务里 event_date 常写成 ISO，只认中文写法会白判一次。
    """
    import re

    days: set = set()
    for text in _as_texts(value):
        for m in re.finditer(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?", text):
            days.add((int(m.group(2)), int(m.group(3))))
        for m in re.finditer(r"(\d{1,2})月(\d{1,2})日", text):
            days.add((int(m.group(1)), int(m.group(2))))
    return days


def check_event_date_consistency(artifact: Dict[str, Any], crit: Dict[str, Any],
                                 item: Dict[str, Any]) -> Dict[str, Any]:
    """事件日期一致：事实行里写的日期必须就是 event_date 那一天。

    这条专抓「把前天开的会说成昨天」：会议日期由事实自报，不对就 FAIL；
    没给 event_date 就等于没承诺，判不了。
    """
    event = artifact.get("event_date")
    allowed = _event_days(event)
    for extra in _as_list_values(crit.get("allow")):
        allowed |= _event_days(extra)
    if not allowed:
        return _verdict("UNJUDGEABLE", {"reason": f"没有可解析的 event_date：{event!r}"})
    facts = artifact.get("facts")
    if facts is None:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 facts，日期无从比对"})
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts)
    seen, wrong = set(), []
    for row in rows:
        for text in _fact_texts(row):
            for day in _event_days(text):
                seen.add(day)
                if day not in allowed:
                    wrong.append(f"{day[0]}月{day[1]}日（依据写的是 {event}）")
    return _verdict("FAIL" if wrong else "PASS",
                    {"event_date": event, "allowed": sorted(allowed),
                     "dates_in_facts": sorted(seen), "mismatched": wrong[:5]})


def _as_texts(obj: Any) -> List[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [v for v in obj.values() if isinstance(v, str)]
    if isinstance(obj, (list, tuple)):
        return [v for v in obj if isinstance(v, str)]
    return []


#: 事实行里算「正文」的字段：**排除元数据键**，而不是只认几个固定键。
#: 排除法两头都对：业务键（展望/描述/结论）里的推断词照样抓，
#: url/query 里的 2026-12/09 与观点词不会被当成事实表述。
_META_TEXT_KEYS = {"url", "query", "source", "link", "href", "id", "basis", "cite",
                   "citation", "ref", "date", "as_of", "event_date", "ts", "captured_at",
                   "interface", "degraded", "note"}


def _fact_texts(row: Any) -> List[str]:
    if isinstance(row, str):
        return [row]
    if isinstance(row, dict):
        return [v for k, v in row.items()
                if k not in _META_TEXT_KEYS and isinstance(v, str)]
    return []


def _as_list_values(obj: Any) -> List[Any]:
    if obj is None:
        return []
    return list(obj) if isinstance(obj, (list, tuple)) else [obj]


def check_rank_complete(artifact: Dict[str, Any], crit: Dict[str, Any],
                        item: Dict[str, Any]) -> Dict[str, Any]:
    """行业全集完整性：条数够、名称与涨跌幅都不缺。少采一半的排名不能叫盘面。"""
    rows = artifact.get("items")
    if not isinstance(rows, (list, tuple)) or not rows:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 items 排名"})
    # 门槛由契约声明的 expected_count 驱动；没有再退回 crit.min。硬编码常量会把采集面当全集。
    declared = artifact.get("expected_count")
    if isinstance(declared, (int, float)):
        need = int(declared)
    elif isinstance(crit.get("min"), (int, float)):
        need = int(crit["min"])
    else:
        need = 30
    bad = [r.get("name") for r in rows
           if not isinstance(r, dict) or not r.get("name") or not isinstance(r.get("pct"), (int, float))]
    evidence = {"rows": len(rows), "need": need, "source": "expected_count" if isinstance(declared, (int, float)) else "crit.min",
                "incomplete": bad[:5]}
    if len(rows) < need:
        return _verdict("FAIL", {**evidence, "reason": f"行业条数不足（{len(rows)}<{need}）"})
    return _verdict("FAIL" if bad else "PASS", evidence)


def check_rank_disjoint(artifact: Dict[str, Any], crit: Dict[str, Any],
                        item: Dict[str, Any]) -> Dict[str, Any]:
    """强/弱名单必须互斥且各自不重复：同一行业同时进 Top 和 Bottom 就是算错了。"""
    top = artifact.get("top")
    bottom = artifact.get("bottom")
    if not isinstance(top, (list, tuple)) or not isinstance(bottom, (list, tuple)):
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 top/bottom 名单"})
    top_names = [str(r.get("name") if isinstance(r, dict) else r) for r in top]
    bottom_names = [str(r.get("name") if isinstance(r, dict) else r) for r in bottom]
    overlap = sorted(set(top_names) & set(bottom_names))
    dup_top = sorted({n for n in top_names if top_names.count(n) > 1})
    dup_bottom = sorted({n for n in bottom_names if bottom_names.count(n) > 1})
    bad = overlap or dup_top or dup_bottom
    return _verdict("FAIL" if bad else "PASS",
                    {"overlap": overlap, "dup_top": dup_top, "dup_bottom": dup_bottom,
                     "top": len(top_names), "bottom": len(bottom_names)})


def check_pct_sanity(artifact: Dict[str, Any], crit: Dict[str, Any],
                     item: Dict[str, Any]) -> Dict[str, Any]:
    """涨跌幅自洽：幅度在合理区间、强名单降序、弱名单升序、两单不交叉。"""
    rows = artifact.get("items")
    top = artifact.get("top")
    bottom = artifact.get("bottom")
    if not isinstance(rows, (list, tuple)) or not rows:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 items"})
    limit = crit.get("limit") if isinstance(crit.get("limit"), (int, float)) else 20.0
    out_of_range = [r.get("name") for r in rows
                    if isinstance(r, dict) and isinstance(r.get("pct"), (int, float))
                    and abs(r["pct"]) > limit]
    problems = []
    if out_of_range:
        problems.append(f"涨跌幅超范围：{out_of_range[:5]}")
    if isinstance(top, list) and top and all(isinstance(r, dict) for r in top):
        pcts = [r["pct"] for r in top]
        if pcts != sorted(pcts, reverse=True):
            problems.append("强名单未按涨跌幅降序")
    if isinstance(bottom, list) and bottom and all(isinstance(r, dict) for r in bottom):
        pcts = [r["pct"] for r in bottom]
        if pcts != sorted(pcts):
            problems.append("弱名单未按涨跌幅升序")
    if isinstance(top, list) and isinstance(bottom, list) and top and bottom \
            and all(isinstance(r, dict) for r in top + bottom):
        if min(r["pct"] for r in top) < max(r["pct"] for r in bottom):
            problems.append("强弱名单交叉（Top 的涨幅低于 Bottom）")
    return _verdict("FAIL" if problems else "PASS",
                    {"limit": limit, "problems": problems,
                     "items": len(rows), "range": [min(r["pct"] for r in rows if isinstance(r.get("pct"), (int, float))),
                                                   max(r["pct"] for r in rows if isinstance(r.get("pct"), (int, float)))]})


#: 来源等级：政府/国际组织 > 权威媒体/机构 > 其他
_TIER1_DOMAINS = ("gov.cn", "sec.gov", "federalreserve.gov", "imf.org", "worldbank.org",
                  "ecb.europa.eu", "oecd.org", "stats.gov", "pbc.gov", "miit.gov",
                  "ndrc.gov", "customs.gov", "eia.gov", "usda.gov", "who.int")
_TIER2_DOMAINS = ("reuters.com", "bloomberg.com", "ft.com", "wsj.com", "xinhuanet.com",
                  "news.cn", "people.com.cn", "chinanews.com.cn", "cs.com.cn",
                  "yicai.com", "caixin.com", "cls.cn", "stcn.com",
                  # 央媒/官方新闻站与主流财经媒体：真实任务里最先用到，缺了会把权威来源判成低等级
                  "cnr.cn", "gmw.cn", "cctv.com", "china.com.cn", "ce.cn",
                  "chinadaily.com.cn", "thepaper.cn", "21jingji.com", "eeo.com.cn",
                  "nbd.com.cn", "sina.com.cn", "eastmoney.com", "hexun.com",
                  "10jqka.com.cn", "xueqiu.com")


def _domain_tier(url: str) -> int:
    host = _url_host(url)
    if _host_in_domains(host, _TIER1_DOMAINS):
        return 1
    if _host_in_domains(host, _TIER2_DOMAINS):
        return 2
    return 3


def check_citation_tier(artifact: Dict[str, Any], crit: Dict[str, Any],
                        item: Dict[str, Any]) -> Dict[str, Any]:
    """引用来源等级：低于 min_tier（默认 2 = 权威媒体）判 FAIL；无引用判不了。"""
    cites = _citations(artifact)
    if not cites:
        return _verdict("UNJUDGEABLE", {"reason": "没有 citations，来源等级无从判定"})
    min_tier = crit.get("min_tier")
    min_tier = int(min_tier) if isinstance(min_tier, (int, float)) else 2
    tiers = [{"url": c.get("url"), "tier": _domain_tier(c.get("url"))} for c in cites]
    low = [t for t in tiers if t["tier"] > min_tier]
    return _verdict("FAIL" if low else "PASS",
                    {"min_tier": min_tier, "tiers": tiers[:8], "below_min": low[:5]})


# ── 域边界：DataHub 只装股票/期货/期权，其余全部是 ak-data 的补集
#: 域 → 唯一合法的提供方。放错域就是错，不是“能取到就行”。
_DOMAIN_PROVIDER = {
    "datahub.stock": "datahub",
    "datahub.futures": "datahub",
    "datahub.option": "datahub",
    "ak_data.edb": "ak_data",
    "ak_data.bond": "ak_data",
    "ak_data.house": "ak_data",
}


def check_domain_routing(artifact: Dict[str, Any], crit: Dict[str, Any],
                         item: Dict[str, Any]) -> Dict[str, Any]:
    """字段必须来自它所属的域：行业行情/资金流归 datahub.stock，
    产能利用率/工业增加值归 ak_data.edb。缺域回执 → 判不了（不许拿行情冒充基本面）。
    """
    fields = [f for f in (item.get("fields") or []) if isinstance(f, dict)]
    if not fields:
        return _verdict("UNJUDGEABLE", {"reason": "契约没有为字段声明 domain"})
    sources = artifact.get("sources")
    if not isinstance(sources, dict) or not sources:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 sources（各域取数回执）"})
    wrong: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    for f in fields:
        key = str(f.get("key") or "")
        domain = str(f.get("domain") or "")
        if not domain:
            missing.append({"field": key, "reason": "未声明 domain"})
            continue
        got = sources.get(domain)
        if got is None:
            missing.append({"field": key, "domain": domain, "reason": "该域没有取数回执"})
            continue
        if isinstance(got, dict) and got.get("available") is False:
            missing.append({"field": key, "domain": domain,
                            "reason": str(got.get("reason") or "该域取数不可用")})
            continue
        provider = str(got.get("provider") if isinstance(got, dict) else got)
        expect = _DOMAIN_PROVIDER.get(domain)
        if expect and provider != expect:
            wrong.append({"field": key, "domain": domain, "provider": provider,
                          "expect": expect})
    evidence = {"wrong_domain": wrong, "missing_domain": missing,
                "sources": {k: (v.get("provider") if isinstance(v, dict) else v)
                            for k, v in sources.items()}}
    if wrong:
        return _verdict("FAIL", evidence)
    if missing:
        return _verdict("UNJUDGEABLE", evidence)
    return _verdict("PASS", evidence)


def check_flow_divergence(artifact: Dict[str, Any], crit: Dict[str, Any],
                          item: Dict[str, Any]) -> Dict[str, Any]:
    """涨但资金净流出：方向不一致，判不了「好坏」，但必须披露（LOW_CONFIDENCE，不是 FAIL）。"""
    rows = artifact.get("items")
    if not isinstance(rows, (list, tuple)) or not rows:
        return _verdict("UNJUDGEABLE", {"reason": "产物没有 items"})
    div = [{"name": r.get("name"), "pct": r.get("pct"), "net_inflow": r.get("net_inflow")}
           for r in rows if isinstance(r, dict)
           and isinstance(r.get("pct"), (int, float))
           and isinstance(r.get("net_inflow"), (int, float))
           and r["pct"] > 0 > r["net_inflow"]]
    if div:
        return _verdict("LOW_CONFIDENCE",
                        {"divergence": sorted(div, key=lambda r: r["net_inflow"])[:6],
                         "count": len(div),
                         "reason": "涨但资金净流出，方向不一致，需在报告里披露"})
    return _verdict("PASS", {"count": 0})


def check_label_sign(artifact: Dict[str, Any], crit: Dict[str, Any],
                     item: Dict[str, Any]) -> Dict[str, Any]:
    """名单标签必须与收益符号一致：全为正却写「下跌」就是错，普涨日只能说「涨幅最小」。"""
    bottom = artifact.get("bottom")
    labels = artifact.get("labels") if isinstance(artifact.get("labels"), dict) else {}
    if not isinstance(bottom, (list, tuple)) or not bottom:
        return _verdict("UNJUDGEABLE", {"reason": "没有 bottom 名单，标签无从校验"})
    pcts = [r.get("pct") for r in bottom if isinstance(r, dict)]
    if not pcts or any(not isinstance(p, (int, float)) for p in pcts):
        return _verdict("UNJUDGEABLE", {"reason": "bottom 没有数值涨跌幅"})
    label = str(labels.get("bottom") or labels.get("weak") or "")
    if not label:
        return _verdict("UNJUDGEABLE", {"reason": "没有声明 bottom 标签"})
    down_words = ("跌", "下挫", "走弱", "loss", "decline")
    if min(pcts) > 0 and any(w in label.lower() or w in label for w in down_words):
        return _verdict("FAIL", {"label": label, "min_pct": min(pcts),
                                 "reason": "全部为正收益却标成下跌"})
    if max(pcts) < 0 and ("涨" in label or "gain" in label.lower()):
        return _verdict("FAIL", {"label": label, "max_pct": max(pcts),
                                 "reason": "全部为负收益却标成上涨"})
    return _verdict("PASS", {"label": label, "range": [min(pcts), max(pcts)]})


def check_source_level(artifact: Dict[str, Any], crit: Dict[str, Any],
                       item: Dict[str, Any]) -> Dict[str, Any]:
    """转述层级：1 通稿原文 / 2 官方媒体转述 / 3 机构解读。facts 只允许 ≤ max_level。"""
    facts = artifact.get("facts")
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts or [])
    if not rows:
        return _verdict("UNJUDGEABLE", {"reason": "没有 facts"})
    levels: List[int] = []
    for row in rows:
        if not isinstance(row, dict):
            return _verdict("UNJUDGEABLE", {"reason": "事实行不是对象，无法读 source_level"})
        lv = row.get("source_level")
        if not isinstance(lv, (int, float)):
            return _verdict("UNJUDGEABLE", {"reason": f"事实行 {row.get('id')} 没有 source_level"})
        levels.append(int(lv))
    max_level = int(crit.get("max_level") or 2)
    over = [i for i, lv in enumerate(levels) if lv > max_level]
    return _verdict("FAIL" if over else "PASS",
                    {"levels": levels, "max_level": max_level, "over_index": over[:5]})


def check_full_text_required(artifact: Dict[str, Any], crit: Dict[str, Any],
                             item: Dict[str, Any]) -> Dict[str, Any]:
    """政策会议类必须引通稿原文（gov.cn / news.cn 等官方发布）。

    拿不到原文不是「编造」，但绝不能当通过了：判 UNJUDGEABLE，报告强制标「仅二手转述」。
    """
    url = str(artifact.get("full_text_url") or "")
    if not url:
        return _verdict("UNJUDGEABLE",
                        {"reason": "没有通稿原文 url，事实全部来自转述", "missing": ["full_text"]})
    host = _url_host(url)
    if not _host_in_domains(host, _FULLTEXT_DOMAINS):
        return _verdict("FAIL", {"url": url, "host": host,
                                 "reason": "原文必须来自官方发布（gov.cn/news.cn 等官网及其子域）"})
    cites = _citations(artifact) or []
    if not any(str(c.get("url")) == url for c in cites):
        return _verdict("FAIL", {"url": url, "reason": "原文 url 未进 citations，不可回查"})
    return _verdict("PASS", {"url": url})


def check_full_text_verbatim(artifact: Dict[str, Any], crit: Dict[str, Any],
                             item: Dict[str, Any]) -> Dict[str, Any]:
    """正文逐句核对：facts 的 quote 必须能在通稿正文里定位。

    比「有没有官方域 url」更难糊弄：url 可以填个首页，正文却对不上。
    只比关键句、不回传全文（省 token）；没附正文/没写 quote 一律判不了，
    不拿「没附」当通过，也不当失败。
    """
    body = str(artifact.get("full_text_text") or artifact.get("full_text") or "")
    url = str(artifact.get("full_text_url") or "")
    if not body:
        return _verdict("UNJUDGEABLE",
                        {"reason": "未附通稿正文（full_text_text），无法逐句核对",
                         "url": url, "missing": ["full_text_text"]})
    facts = artifact.get("facts")
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts or [])
    if not rows:
        return _verdict("UNJUDGEABLE", {"reason": "没有 facts，无从核对"})
    min_ratio = crit.get("min_ratio")
    min_ratio = float(min_ratio) if isinstance(min_ratio, (int, float)) else 0.85
    res = _fulltext.compare_facts(rows, body, min_ratio=min_ratio)
    base = {"total": res["total"], "matched": res["matched"], "min_ratio": min_ratio,
            "body_chars": res["body_chars"],
            "coverage": round(res["matched"] / res["total"], 3) if res["total"] else 0.0}
    if res["no_quote"]:
        return _verdict("UNJUDGEABLE", {**base,
                                        "reason": "事实行缺 quote（原文摘句），核对不了",
                                        "no_quote": res["no_quote"][:5]})
    if res["missed"]:
        return _verdict("FAIL", {**base, "missed": res["missed"][:5]})
    return _verdict("PASS", base)


def check_time_anchors(artifact: Dict[str, Any], crit: Dict[str, Any],
                       item: Dict[str, Any]) -> Dict[str, Any]:
    """时效双锚：as_of（数据时点）必须贴着 captured_at（抓取时点），
    且 event_date 不得晚于抓取时间。只有 as_of 自报就能被「写成今天」绕过。
    """
    as_of = artifact.get("as_of")
    captured = artifact.get("captured_at")
    if not as_of or not captured:
        return _verdict("UNJUDGEABLE",
                        {"reason": f"缺 as_of 或 captured_at：{as_of!r} / {captured!r}"})
    ts_asof, ts_cap = _parse_ts(as_of), _parse_ts(captured)
    if ts_asof is None or ts_cap is None:
        return _verdict("UNJUDGEABLE", {"reason": "时间戳解析失败"})
    window = float(crit.get("window_days") or 1)
    drift = abs(ts_asof - ts_cap) / 86400.0
    problems: List[str] = []
    if drift > window:
        problems.append(f"as_of 与 captured_at 相差 {drift:.1f} 天（> {window:g}）")
    ts_event = _parse_ts(artifact.get("event_date")) if artifact.get("event_date") else None
    if ts_event and ts_event > ts_cap + 86400:
        problems.append("event_date 晚于抓取时间（事件尚未发生）")
    return _verdict("FAIL" if problems else "PASS",
                    {"as_of": as_of, "captured_at": captured,
                     "event_date": artifact.get("event_date"),
                     "drift_days": round(drift, 2), "problems": problems})


#: 已实现的检查。契约里出现表外的 check → UNJUDGEABLE，**不默认通过**。
CHECKS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = {
    "fields_contract": check_fields_contract,
    "provenance_fields": check_provenance_fields,
    "identity": check_identity,
    "unit_magnitude": check_unit_magnitude,
    "min_citations": check_min_citations,
    "dedup": check_dedup,
    "tradable": check_tradable,
    # 新闻类任务的四项：来源、时效、事实/推断分离、来源等级
    "source_url_required": check_source_url_required,
    "freshness_window": check_freshness_window,
    "fact_inference_split": check_fact_inference_split,
    "citation_tier": check_citation_tier,
    "event_date_consistency": check_event_date_consistency,
    # 行业/板块排名类：全集完整、强弱互斥、涨跌幅自洽
    "rank_complete": check_rank_complete,
    "rank_disjoint": check_rank_disjoint,
    "pct_sanity": check_pct_sanity,
    # 域边界与呈现口径
    "domain_routing": check_domain_routing,
    "flow_divergence": check_flow_divergence,
    "label_sign": check_label_sign,
    "source_level": check_source_level,
    "full_text_required": check_full_text_required,
    "full_text_verbatim": check_full_text_verbatim,
    "time_anchors": check_time_anchors,
}


def register_check(name: str, fn: Callable) -> None:
    """项目侧补自己的检查实现；没补的就是判不了，不会被当成通过。"""
    CHECKS[str(name)] = fn


# ───────────────────────────────────────────────────────────── 单条判据
def judge_criterion(crit: Dict[str, Any], artifact: Any, item: Dict[str, Any],
                    scores: Optional[Dict[str, Any]] = None,
                    min_confidence: float = 0.7) -> Dict[str, Any]:
    kind = crit.get("kind")
    base = {"id": crit.get("id"), "kind": kind,
            "statement": crit.get("statement"), "check": crit.get("check")}
    if artifact is None:
        return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                "evidence": {"reason": "没有该子任务的产物"}}
    if not isinstance(artifact, dict):
        return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                "evidence": {"reason": "产物不是对象，无法判定"}}

    if kind == "assert":
        if crit.get("command"):
            # 命令型判据要真实执行才有意义；本模块不替调用方下结论
            return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                    "evidence": {"reason": "command 型判据需由执行器运行后回填结果"}}
        fn = CHECKS.get(str(crit.get("check") or ""))
        if fn is None:
            return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                    "evidence": {"reason": f"检查 `{crit.get('check')}` 没有实现，判不了"}}
        got = fn(artifact, crit, item)
        status = got["status"]
        conf = float(crit.get("confidence", 0.9))
        if status == "PASS" and conf < min_confidence:
            status = "LOW_CONFIDENCE"
        return {**base, "status": status, "confidence": conf, "evidence": got["evidence"]}

    if kind == "compare":
        baseline = crit.get("baseline")
        if not isinstance(baseline, dict):
            return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                    "evidence": {"reason": "baseline 需为对象，逐键比对"}}
        tol = crit.get("tolerance")
        tol = float(tol) if isinstance(tol, (int, float)) else 0.0
        diffs: Dict[str, Any] = {}
        for key, want in baseline.items():
            got = artifact.get(key)
            if got is None:
                return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                        "evidence": {"reason": f"产物缺少比对字段 {key}"}}
            if isinstance(want, (int, float)) and isinstance(got, (int, float)):
                if abs(float(got) - float(want)) > tol * max(1.0, abs(float(want))):
                    diffs[key] = {"want": want, "got": got}
            elif got != want:
                diffs[key] = {"want": want, "got": got}
        conf = float(crit.get("confidence", 0.85))
        return {**base, "status": "FAIL" if diffs else "PASS", "confidence": conf,
                "evidence": {"diffs": diffs, "tolerance": tol}}

    if kind == "score":
        provided = dict(artifact.get("scores") or {})
        provided.update(scores or {})
        value = provided.get(str(crit.get("id")))
        if not isinstance(value, (int, float)):
            return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
                    "evidence": {"reason": "评分型判据没有分数：本模块不打分，"
                                           "需由评分器/模型经 scores 传入"}}
        threshold = float(crit.get("threshold"))
        conf = float(crit.get("confidence", 0.6))
        evidence = {"score": float(value), "threshold": threshold,
                    "rubric": crit.get("rubric")}
        if value < threshold:
            return {**base, "status": "FAIL", "confidence": conf, "evidence": evidence}
        if conf < min_confidence:
            return {**base, "status": "LOW_CONFIDENCE", "confidence": conf,
                    "evidence": {**evidence, "reason": "过了阈值但置信度不够，明示怀疑"}}
        return {**base, "status": "PASS", "confidence": conf, "evidence": evidence}

    return {**base, "status": "UNJUDGEABLE", "confidence": 0.0,
            "evidence": {"reason": "判据类型不可机器判定"}}


# ───────────────────────────────────────────────────────────── 主入口
def accept(record_or_contract: Dict[str, Any], artifacts: Dict[str, Any], *,
           scores: Optional[Dict[str, Any]] = None,
           min_confidence: float = 0.7) -> Dict[str, Any]:
    """对一份冻结契约做执行期验收。

    record_or_contract  gate 的记录或其中的 contract（只认冻结契约，不接收口头标准）
    artifacts           {task_id: 产物}；没有产物的子任务逐项 UNJUDGEABLE
    scores              {criterion_id: 分数}，评分型判据专用
    """
    contract = record_or_contract.get("contract") or record_or_contract
    if not isinstance(contract, dict) or not contract.get("items"):
        return {"ok": False, "delivery_status": "UNJUDGEABLE", "items": [],
                "summary": {}, "reason": "没有冻结契约，验收无标准可依"}
    items_out: List[Dict[str, Any]] = []
    for item in contract["items"]:
        tid = item["task_id"]
        artifact = artifacts.get(tid)
        cap = item.get("confidence_cap")
        results = [judge_criterion(c, artifact, item, scores, min_confidence)
                   for c in item.get("criteria") or []]
        statuses = [r["status"] for r in results]
        verdict = ("FAIL" if "FAIL" in statuses else
                   "UNJUDGEABLE" if "UNJUDGEABLE" in statuses else
                   "LOW_CONFIDENCE" if "LOW_CONFIDENCE" in statuses else "PASS")
        confidences = [r["confidence"] for r in results if r["status"] != "UNJUDGEABLE"]
        confidence = round(min(confidences), 3) if confidences else 0.0
        capped = False
        if item.get("known_risk") and isinstance(cap, (int, float)) and confidence > cap:
            confidence, capped = round(float(cap), 3), True
        items_out.append({"task_id": tid, "verdict": verdict, "confidence": confidence,
                          "known_risk": bool(item.get("known_risk")),
                          "unverified": bool(item.get("unverified")),
                          "confidence_capped": capped, "criteria": results})
    summary = {
        "total": len(items_out),
        "by_verdict": {k: sum(1 for i in items_out if i["verdict"] == k) for k in VERDICTS},
        "unjudgeable": [i["task_id"] for i in items_out if i["verdict"] == "UNJUDGEABLE"],
        "low_confidence": [i["task_id"] for i in items_out if i["verdict"] == "LOW_CONFIDENCE"],
        "failed": [i["task_id"] for i in items_out if i["verdict"] == "FAIL"],
        "known_risk": [i["task_id"] for i in items_out if i["known_risk"]],
        "unverified": [i["task_id"] for i in items_out if i["unverified"]],
    }
    status = ("FAIL" if summary["failed"] else
              "PASS_WITH_RISK" if (summary["unjudgeable"] or summary["low_confidence"]
                                   or summary["known_risk"] or summary["unverified"])
              else "PASS")
    return {"ok": status in ("PASS", "PASS_WITH_RISK"), "delivery_status": status,
            "fingerprint": contract.get("fingerprint"), "items": items_out,
            "summary": summary, "reason": ""}


# ───────────────────────────────────────────────────────────── 报告
def acceptance_section(result: Dict[str, Any]) -> str:
    """执行期验收章节：派单前裁决（plan_audit）之后，交付前的第二道判定。"""
    s = result.get("summary") or {}
    lines = ["### 执行期验收（对照冻结契约）", "",
             f"- 验收结论：**{result.get('delivery_status')}**"
             f"（契约指纹 `{result.get('fingerprint')}`）",
             f"- 通过 {s.get('by_verdict', {}).get('PASS', 0)} / "
             f"不通过 {len(s.get('failed') or [])} / "
             f"低置信 {len(s.get('low_confidence') or [])} / "
             f"判不了 {len(s.get('unjudgeable') or [])}",
             ""]
    if s.get("unjudgeable"):
        lines.append(f"- ⚠️ 判不了（**不算通过**）：{'、'.join(s['unjudgeable'])}")
    if s.get("low_confidence"):
        lines.append(f"- ⚠️ 低置信（明示怀疑）：{'、'.join(s['low_confidence'])}")
    if s.get("known_risk"):
        lines.append(f"- 覆盖派单遗留风险：{'、'.join(s['known_risk'])}"
                     "（验收置信度已按审计原值封顶）")
    lines += ["", "| 子任务 | 验收 | 置信度 | 判据明细 |", "|---|---|---|---|"]
    for item in result.get("items") or []:
        detail = "<br>".join(
            f"{c['id']} `{c['status']}`" +
            (f"：{c['evidence'].get('reason')}" if c.get("evidence", {}).get("reason") else "")
            for c in item.get("criteria") or [])
        cap = "（已封顶）" if item.get("confidence_capped") else ""
        lines.append(f"| {item['task_id']} | {item['verdict']} | "
                     f"{item['confidence']}{cap} | {detail} |")
    lines.append("")
    return "\n".join(lines)
