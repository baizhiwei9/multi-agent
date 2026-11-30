"""发言的证据门槛：结论可以尖锐，但必须挂得上一条可核对的事实。

为什么单做一层
------------
辩论里最劣质的输出不是"错"，而是"只表态不举证"：说「加息不影响债市」，
却不给「MA40 没有下穿 MA160」这种别人能核对的事实。这种句子在报告里看着很像观点，
实际上无法被证伪，也无法被采纳。

这里的判据只有两条，都能机械检查：

1. **结论**：有显式的 `立场/方向/裁决/结论` 标记（多/空/观望、BULL/BEAR/NEUTRAL、
   维持/推翻/降档/作废、建议…）；
2. **证据**：至少一条"可核对事实"——数字带单位（bp/pp/%/元/手/成/倍）、
   字段=数值（MA40=135.542、spread_bp=38.78、pct_250d=0.076、DR007=1.3799）、
   或日期+数值同现。

没证据不等于必须闭嘴：可以写「证据不足：维持对方结论」——这算诚实，不算硬伤，
但**不允许**在这种情况下给方向。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

CONCLUSION_RE = re.compile(
    r"(立场|方向|判断|结论|裁决|建议)\s*[:：]\s*\S+"
    r"|(维持|推翻|降档|作废|观望|维持原结论)"
    r"|(BULL|BEAR|NEUTRAL)\b", re.I)

FACT_RES = (
    re.compile(r"[+\-−]?\d+(?:\.\d+)?\s*(?:bp|pp|%|元|手|成|倍|个交易日|日|月|年)"),
    re.compile(r"(?:MA\d{2,3}|spread_bp|pct_250d|DR007|CN10Y|CN2Y|US10Y|US2Y|"
               r"收盘|成交量|收益率|分位|利差)\s*[=＝:：]?\s*[+\-−]?\d+(?:\.\d+)?"),
    re.compile(r"\d{4}-\d{2}-\d{2}[^\n]{0,40}?\d+(?:\.\d+)?"),
    re.compile(r"[+\-−]\d+(?:\.\d+)?\s*(?:bp|%)"),
)

HONEST_GAP_RE = re.compile(r"(证据不足|未实测|无法核实|没有可核对|缺(?:少)?数据|无证据)")

DIRECTIONAL_RE = re.compile(r"(做多|做空|看多|看空|加仓|减仓|清仓|做陡|做平|多单|空单)")


def facts_in(text: str) -> List[str]:
    """抽出所有能核对的事实片段（去重、保序）。"""
    out: List[str] = []
    for pattern in FACT_RES:
        for m in pattern.finditer(str(text or "")):
            piece = m.group(0).strip()
            if piece and piece not in out:
                out.append(piece)
    return out


def check(text: str) -> Dict[str, Any]:
    """机械判定：有没有明确结论、有没有可核对证据、是不是诚实认缺。"""
    body = str(text or "")
    has_conclusion = bool(CONCLUSION_RE.search(body))
    facts = facts_in(body)
    honest = bool(HONEST_GAP_RE.search(body))
    missing: List[str] = []
    if not has_conclusion:
        missing.append("明确结论（立场/方向/裁决/结论）")
    if not facts:
        missing.append("可核对证据（字段=数值 或 数字+单位/日期）")
    # 「证据不足：维持对方结论」算合格发言：有结论、且诚实认缺——但不许同时给方向
    risky = (not facts) and bool(DIRECTIONAL_RE.search(body))
    ok = has_conclusion and (bool(facts) or (honest and not risky))
    return {"ok": ok, "has_conclusion": has_conclusion,
            "facts": facts, "honest": honest, "missing": missing,
            "directional_without_evidence": risky}


def attach(out: Dict[str, Any], text: str) -> Dict[str, Any]:
    """把判定结果挂到发言字典上（不改模型原文）。"""
    verdict = check(text)
    out["evidence_ok"] = verdict["ok"]
    out["evidence_facts"] = verdict["facts"][:6]
    out["evidence_missing"] = verdict["missing"]
    if verdict["directional_without_evidence"]:
        out["evidence_gap"] = "给了方向却没有可核对证据"
    elif not verdict["ok"] and verdict["honest"]:
        out["evidence_gap"] = "诚实认缺（可接受，但不构成结论）"
    return out


def retry_hint(missing: List[str]) -> str:
    """重答时追加的硬约束（只在没达标时才发）。"""
    return ("\n\n【上一版不达标，必须重写】缺少：" + "；".join(missing) + "。"
            "每条判断后面必须跟一条可核对事实，格式：`证据：<字段>=<数值><单位>（<日期>）`。"
            "例如「证据：MA40=135.542 > MA160=135.426（2026-11-27）」。"
            "拿不出事实就写「证据不足：维持对方结论」，不许只凭立场反驳。")
