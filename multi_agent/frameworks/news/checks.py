"""新闻/文本论证类的验收判据（从 core 的 plan_accept 下沉而来）。

分层约定：core（`integrations/plan_accept.py`）只放判定引擎与通用底座 +
`register_check` 扩展点；**本模块才是新闻类判据的归属地**——引用、时效、
事实与推断分离、来源等级、事件日期、通稿原文、正文逐句核对、引用条数。

加载即注册：`import multi_agent.frameworks.news` 会调用 `register()`，
把下列判据挂进 core 的 CHECKS。不加载它的任务（游戏、选股等）看不到这些
判据，也不会因为「没有新闻引用」被卡住。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ...integrations.plan_accept import register_check
from ...integrations.plan_check_base import (META_KEYS, host_in_domains, parse_ts,
                                            url_host, verdict)

from . import fulltext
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
_INFERENCE_WORDS = ("预计", "有望", "或将", "可能", "推测", "判断为", "我们认为", "should",
                    "likely", "expected to",
                    # 真实新闻里最常见的「把解读写成事实」：媒体/机构观点必须进 inference 段
                    "解读为", "解读称", "分析认为", "机构认为", "券商认为", "市场认为",
                    "有望迎来", "值得期待")
_META_TEXT_KEYS = {"url", "query", "source", "link", "href", "id", "basis", "cite",
                   "citation", "ref", "date", "as_of", "event_date", "ts", "captured_at",
                   "interface", "degraded", "note"}

def _citations(artifact: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    cites = artifact.get("citations") or artifact.get("references")
    if not isinstance(cites, (list, tuple)):
        return None
    return [c for c in cites if isinstance(c, dict)]

def _walk_numbers(obj: Any, out: Optional[List[Tuple[str, float]]] = None) -> List[Tuple[str, float]]:
    out = out if out is not None else []
    if isinstance(obj, dict):
        for k, v in obj.items():
            # 元数据里的数字（转述层级、置信度、版本号）不是业务数字，不能触发「必须有来源」
            if k in META_KEYS or k in ("source_level", "confidence", "version", "expected_count"):
                continue
            _walk_numbers(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _walk_numbers(v, out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out.append(("", float(obj)))
    return out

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

def _domain_tier(url: str) -> int:
    host = url_host(url)
    if host_in_domains(host, _TIER1_DOMAINS):
        return 1
    if host_in_domains(host, _TIER2_DOMAINS):
        return 2
    return 3

def check_source_url_required(artifact: Dict[str, Any], crit: Dict[str, Any],
                              item: Dict[str, Any]) -> Dict[str, Any]:
    """数字/份额类陈述必须带 url + query：有数字却没来源 = FAIL，不是「判不了」。

    产物一个数字都没有时无需来源，直接 PASS；有数字就必须给出可核的链接与检索词，
    这样「新闻里的数从哪来」才有答案，而不是靠文风像不像。
    """
    numbers = _walk_numbers(artifact.get("facts")) + _walk_numbers(
        {k: v for k, v in artifact.items() if k not in ("facts", "citations", "references")})
    if not numbers:
        return verdict("PASS", {"numbers": 0, "reason": "产物无数字，无需来源"})
    cites = _citations(artifact)
    if cites is None:
        return verdict("FAIL", {"numbers": len(numbers),
                                 "reason": "产物有数字却没有 citations/references"})
    missing = [c for c in cites
               if not str(c.get("url") or "").startswith(("http://", "https://"))
               or not str(c.get("query") or "").strip()]
    return verdict("FAIL" if missing else "PASS",
                    {"numbers": len(numbers), "citations": len(cites),
                     "incomplete": [{k: c.get(k) for k in ("url", "query")}
                                    for c in missing[:5]]})

def check_freshness_window(artifact: Dict[str, Any], crit: Dict[str, Any],
                           item: Dict[str, Any]) -> Dict[str, Any]:
    """新闻时效：as_of 距今超过窗口判 FAIL；没有 as_of 就是判不了（不默认新鲜）。"""
    import time as _time

    as_of = artifact.get("as_of") or (artifact.get("facts") or {}).get("as_of")
    ts = parse_ts(as_of)
    if ts is None:
        return verdict("UNJUDGEABLE", {"reason": f"没有可解析的 as_of：{as_of!r}",
                                        "as_of": as_of})
    window = crit.get("window_days")
    window = float(window) if isinstance(window, (int, float)) else 1.0
    age_days = round((_time.time() - ts) / 86400.0, 2)
    ok = age_days <= window
    return verdict("PASS" if ok else "FAIL",
                    {"as_of": as_of, "age_days": age_days, "window_days": window})

def check_fact_inference_split(artifact: Dict[str, Any], crit: Dict[str, Any],
                               item: Dict[str, Any]) -> Dict[str, Any]:
    """事实与推断必须分开：要么 facts/inference 两段，要么 claims 每项标 type。

    两种结构都没有 → 判不了（不知道它到底分没分）。facts 段出现推断口吻 → FAIL。
    """
    claims = artifact.get("claims")
    if isinstance(claims, (list, tuple)) and claims:
        bad = [str(c.get("id") or c.get("text"))[:40] for c in claims
               if isinstance(c, dict) and str(c.get("type") or "") not in ("fact", "inference")]
        return verdict("FAIL" if bad else "PASS",
                        {"structure": "claims.type", "untyped": bad})
    facts = artifact.get("facts")
    has_inference = "inference" in artifact
    if not isinstance(facts, (dict, list)) or not has_inference:
        return verdict("UNJUDGEABLE",
                        {"reason": "既没有 claims.type 标注，也没有 facts/inference 两段，"
                                   "无法判定事实与推断是否分开"})
    hits: List[str] = []
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts)
    for row in rows:
        for text in _fact_texts(row):
            if any(w in text for w in _INFERENCE_WORDS):
                hits.append(f"text: {text[:40]}")
    return verdict("FAIL" if hits else "PASS",
                    {"structure": "facts/inference", "inference_phrasing_in_facts": hits[:5]})

def check_citation_tier(artifact: Dict[str, Any], crit: Dict[str, Any],
                        item: Dict[str, Any]) -> Dict[str, Any]:
    """引用来源等级：低于 min_tier（默认 2 = 权威媒体）判 FAIL；无引用判不了。"""
    cites = _citations(artifact)
    if not cites:
        return verdict("UNJUDGEABLE", {"reason": "没有 citations，来源等级无从判定"})
    min_tier = crit.get("min_tier")
    min_tier = int(min_tier) if isinstance(min_tier, (int, float)) else 2
    tiers = [{"url": c.get("url"), "tier": _domain_tier(c.get("url"))} for c in cites]
    low = [t for t in tiers if t["tier"] > min_tier]
    return verdict("FAIL" if low else "PASS",
                    {"min_tier": min_tier, "tiers": tiers[:8], "below_min": low[:5]})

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
        return verdict("UNJUDGEABLE", {"reason": f"没有可解析的 event_date：{event!r}"})
    facts = artifact.get("facts")
    if facts is None:
        return verdict("UNJUDGEABLE", {"reason": "产物没有 facts，日期无从比对"})
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts)
    seen, wrong = set(), []
    for row in rows:
        for text in _fact_texts(row):
            for day in _event_days(text):
                seen.add(day)
                if day not in allowed:
                    wrong.append(f"{day[0]}月{day[1]}日（依据写的是 {event}）")
    return verdict("FAIL" if wrong else "PASS",
                    {"event_date": event, "allowed": sorted(allowed),
                     "dates_in_facts": sorted(seen), "mismatched": wrong[:5]})

def check_source_level(artifact: Dict[str, Any], crit: Dict[str, Any],
                       item: Dict[str, Any]) -> Dict[str, Any]:
    """转述层级：1 通稿原文 / 2 官方媒体转述 / 3 机构解读。facts 只允许 ≤ max_level。"""
    facts = artifact.get("facts")
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts or [])
    if not rows:
        return verdict("UNJUDGEABLE", {"reason": "没有 facts"})
    levels: List[int] = []
    for row in rows:
        if not isinstance(row, dict):
            return verdict("UNJUDGEABLE", {"reason": "事实行不是对象，无法读 source_level"})
        lv = row.get("source_level")
        if not isinstance(lv, (int, float)):
            return verdict("UNJUDGEABLE", {"reason": f"事实行 {row.get('id')} 没有 source_level"})
        levels.append(int(lv))
    max_level = int(crit.get("max_level") or 2)
    over = [i for i, lv in enumerate(levels) if lv > max_level]
    return verdict("FAIL" if over else "PASS",
                    {"levels": levels, "max_level": max_level, "over_index": over[:5]})

def check_full_text_required(artifact: Dict[str, Any], crit: Dict[str, Any],
                             item: Dict[str, Any]) -> Dict[str, Any]:
    """政策会议类必须引通稿原文（gov.cn / news.cn 等官方发布）。

    拿不到原文不是「编造」，但绝不能当通过了：判 UNJUDGEABLE，报告强制标「仅二手转述」。
    """
    url = str(artifact.get("full_text_url") or "")
    if not url:
        return verdict("UNJUDGEABLE",
                        {"reason": "没有通稿原文 url，事实全部来自转述", "missing": ["full_text"]})
    host = url_host(url)
    if not host_in_domains(host, fulltext.OFFICIAL_DOMAINS):
        return verdict("FAIL", {"url": url, "host": host,
                                 "reason": "原文必须来自官方发布（gov.cn/news.cn 等官网及其子域）"})
    cites = _citations(artifact) or []
    if not any(str(c.get("url")) == url for c in cites):
        return verdict("FAIL", {"url": url, "reason": "原文 url 未进 citations，不可回查"})
    return verdict("PASS", {"url": url})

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
        return verdict("UNJUDGEABLE",
                        {"reason": "未附通稿正文（full_text_text），无法逐句核对",
                         "url": url, "missing": ["full_text_text"]})
    facts = artifact.get("facts")
    rows = list(facts.values()) if isinstance(facts, dict) else list(facts or [])
    if not rows:
        return verdict("UNJUDGEABLE", {"reason": "没有 facts，无从核对"})
    min_ratio = crit.get("min_ratio")
    min_ratio = float(min_ratio) if isinstance(min_ratio, (int, float)) else 0.85
    res = fulltext.compare_facts(rows, body, min_ratio=min_ratio)
    base = {"total": res["total"], "matched": res["matched"], "min_ratio": min_ratio,
            "body_chars": res["body_chars"],
            "coverage": round(res["matched"] / res["total"], 3) if res["total"] else 0.0}
    if res["no_quote"]:
        return verdict("UNJUDGEABLE", {**base,
                                        "reason": "事实行缺 quote（原文摘句），核对不了",
                                        "no_quote": res["no_quote"][:5]})
    if res["missed"]:
        return verdict("FAIL", {**base, "missed": res["missed"][:5]})
    return verdict("PASS", base)

def check_min_citations(artifact: Dict[str, Any], crit: Dict[str, Any],
                        item: Dict[str, Any]) -> Dict[str, Any]:
    cites = artifact.get("citations") or artifact.get("references")
    if not isinstance(cites, (list, tuple)):
        return verdict("UNJUDGEABLE", {"reason": "产物没有 citations/references 列表"})
    need = crit.get("min") if isinstance(crit.get("min"), (int, float)) else 2
    return verdict("PASS" if len(cites) >= need else "FAIL",
                    {"citations": len(cites), "min": need})


def _as_texts(obj: Any) -> List[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [v for v in obj.values() if isinstance(v, str)]
    if isinstance(obj, (list, tuple)):
        return [v for v in obj if isinstance(v, str)]
    return []

CHECKS: Dict[str, Any] = {
    "source_url_required": check_source_url_required,
    "freshness_window": check_freshness_window,
    "fact_inference_split": check_fact_inference_split,
    "citation_tier": check_citation_tier,
    "event_date_consistency": check_event_date_consistency,
    "source_level": check_source_level,
    "full_text_required": check_full_text_required,
    "full_text_verbatim": check_full_text_verbatim,
    "min_citations": check_min_citations,
}


def register() -> None:
    """把新闻类判据挂进 core（幂等：同名覆盖即可）。"""
    for name, fn in CHECKS.items():
        register_check(name, fn)
