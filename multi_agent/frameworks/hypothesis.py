"""假设—试验—证伪：没有可否证的假设，就不算在探索。

问题在哪
--------
计划图只会写"步骤"：拉数据 → 算因子 → 回测 → 出报告。每步都能 succeeded，
但**没有一步在问"我的假设成立吗"**。于是"探索"退化成"执行一个项目"，跑完
无论结果好坏都算完成——收益是负的也照样报"已完成"。

三条硬规则
----------
1. **假设必须可否证**：`falsify_if` 写不出"什么结果算否证"，这条假设无效
   （`HypothesisError`）。不可否证的假设 = 事后怎么解释都对 = 不产生知识。
2. **试验必须可执行**：`test` 要写到能跑（命令/接口/区间/统计量），否则无效。
3. **结论只有三态**：`supported` / `refuted` / `inconclusive`；`inconclusive`
   要写缺什么证据，**不许四舍五入成 supported**。否证同样算知识（价值不为零）。

知识增益（`knowledge`）
-----------------------
`answered`：是否有假设被关上（成立或否证）；`new_facts`：本次新增的可复用事实数；
`verdict`：`answered` / `new_knowledge` / `no_gain`。框架据此判断"这一步有没有
回答原问题"，而不是只看 step 是否 succeeded。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

STATUS = ("pending", "supported", "refuted", "inconclusive")
_ACTION_WORDS = ("跑", "算", "拉", "查", "测", "对比", "比较", "回测", "统计", "应用", "集成",
                 "实现", "运行", "选择", "调整", "嵌入", "评估", "分析", "run", "python",
                 "pytest", "grep", "git", "curl", "sql", "calibrate", "test",
                 "backtest", "implement", "execute", "measure", "track", "evaluate",
                 "compare", "compute", "calculate", "simulate", "validate", "verify",
                 "check", "train", "fit", "generate", "output", "report")
_FALSIFY_WORDS = ("<", ">", "≤", "≥", "=", "不", "未", "低", "高", "少", "错", "失败",
                  "为空", "报错", "不一致", "not", "fail", "lower", "higher", "below",
                  "above", "worse", "miss", "empty", "error", "inconsistent", "no")


class HypothesisError(ValueError):
    """假设/试验/否证条件不合法。"""


def make(claim: str, test: str, falsify_if: str, *,
         kind: str = "claim", refs: Optional[Sequence[str]] = None,
         contradicts: Optional[str] = None,
         experiment_id: Optional[str] = None,
         routes: Optional[Sequence[Dict[str, Any]]] = None,
         meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """建一条假设并立刻校验；不合法直接抛，不留一条"看起来像假设"的空壳。

    ``experiment_id`` / ``routes`` / ``meta`` 是通用证据链路：
    * ``experiment_id``：这条假设要由哪个实验/候选配置来检验（应用层可填候选名）；
    * ``routes``：该假设自己的多路证据（route/verdict）；
    * ``meta``：调用方附加信息（模型、轮次、用途等），框架不解释。
    三者必须原样带到 evaluate / ledger，不能在建假设时被丢掉。
    """
    h = {"claim": (claim or "").strip(), "test": (test or "").strip(),
         "falsify_if": (falsify_if or "").strip(), "kind": kind,
         "refs": list(refs or []), "contradicts": contradicts,
         "experiment_id": str(experiment_id or "").strip(),
         "routes": [dict(r) for r in (routes or []) if isinstance(r, dict)],
         "meta": dict(meta or {}),
         "status": "pending", "evidence": [],
         "missing": [], "note": ""}
    issues = validate(h)
    if issues:
        raise HypothesisError("；".join(issues))
    return h


def validate(h: Dict[str, Any]) -> List[str]:
    """返回不合法项清单（空列表 = 合法）。"""
    issues: List[str] = []
    claim = str(h.get("claim") or "").strip()
    test = str(h.get("test") or "").strip()
    fals = str(h.get("falsify_if") or "").strip()
    if len(claim) < 6:
        issues.append("claim 太短：要写清「认为什么成立」，不是关键词")
    test_l = test.lower()
    fals_l = fals.lower()
    if len(test) < 6 or not any(w.lower() in test_l for w in _ACTION_WORDS):
        issues.append("test 不可执行：要写到能跑的动作（命令/接口/区间/统计量）")
    if len(fals) < 6 or not any(w.lower() in fals_l for w in _FALSIFY_WORDS):
        issues.append("falsify_if 缺失或不具体：写不出「什么结果算否证」的假设，事后怎么解释都对")
    if h.get("status") not in STATUS:
        issues.append(f"status 必须是 {STATUS} 之一")
    return issues


def add(agenda: Optional[Sequence[Dict[str, Any]]], h: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把一条已校验的假设并入议程（不自动合并重复 claim）。"""
    out = list(agenda or [])
    if validate(h):
        raise HypothesisError("；".join(validate(h)))
    if any(x.get("claim") == h.get("claim") for x in out):
        raise HypothesisError(f"重复假设：{h.get('claim')}")
    out.append(h)
    return out


def resolve(h: Dict[str, Any], status: str, *, evidence: Any = None,
            missing: Optional[Sequence[str]] = None, note: str = "") -> Dict[str, Any]:
    """结案：`supported` / `refuted` 必须有证据；`inconclusive` 必须写缺什么。"""
    if status not in ("supported", "refuted", "inconclusive"):
        raise HypothesisError(f"结案状态只能是 supported/refuted/inconclusive（当前 {status}）")
    ev = evidence if isinstance(evidence, list) else ([evidence] if evidence else [])
    if status in ("supported", "refuted") and not ev:
        raise HypothesisError(f"{status} 必须附证据（数值/路径/输出片段）")
    if status == "inconclusive" and not missing:
        raise HypothesisError("inconclusive 必须写缺什么证据，别用「不确定」一句话带过")
    out = dict(h)
    out.update(status=status, evidence=ev, missing=list(missing or []), note=note)
    return out


def conflicts(hypotheses: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """互斥假设同时成立 = 证据冲突：至少有一条是错的，不能两边都算知识。"""
    hs = list(hypotheses or [])
    by_claim = {h.get("claim"): h for h in hs}
    out: List[Dict[str, Any]] = []
    for h in hs:
        rival = h.get("contradicts")
        if not rival or rival not in by_claim:
            continue
        r = by_claim[rival]
        if h.get("status") == "supported" and r.get("status") == "supported":
            out.append({"claims": [h.get("claim"), r.get("claim")],
                        "note": "两条互斥假设同时成立：先核证据，不要两边都当结论"})
    return out


def knowledge(hypotheses: Sequence[Dict[str, Any]], *, new_facts: int = 0) -> Dict[str, Any]:
    """把一批假设结案情况折成"有没有长知识"的判定。

    `answered=True` 只要有一条被关上（成立或否证）；否证也算——它把一条路排除掉，
    是负向的确定知识。全 pending/inconclusive 就是 `no_gain`，不能算完成。
    """
    hs = list(hypotheses or [])
    s = sum(1 for h in hs if h.get("status") == "supported")
    r = sum(1 for h in hs if h.get("status") == "refuted")
    i = sum(1 for h in hs if h.get("status") == "inconclusive")
    p = sum(1 for h in hs if h.get("status", "pending") == "pending")
    closed = s + r
    cs = conflicts(hs)
    if cs:
        verdict = "conflict"
    elif closed:
        verdict = "answered_question"
    elif i or p:
        verdict = "new_knowledge" if (new_facts > 0) else "no_gain"
    else:
        verdict = "no_gain"
    return {"total": len(hs), "supported": s, "refuted": r, "inconclusive": i,
            "conflicts": cs,
            "pending": p, "answered": closed > 0, "new_facts": int(new_facts),
            "verdict": verdict}


def format_agenda(agenda: Sequence[Dict[str, Any]]) -> str:
    """一行一条：claim → test → 否证条件 → 状态。"""
    lines = []
    for i, h in enumerate(agenda, 1):
        lines.append(f"{i}. [{h.get('status','pending')}] {h.get('claim')}")
        lines.append(f"   试验：{h.get('test')}")
        lines.append(f"   否证：{h.get('falsify_if')}")
        if h.get("missing"):
            lines.append(f"   缺：{'、'.join(h['missing'])}")
    return "\n".join(lines) if lines else "议程为空：还没有任何可否证的假设。"