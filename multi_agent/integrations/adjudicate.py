"""外部裁决：把一句结论拆成可证伪的原因，逐条判，再汇总。

为什么单独一层
--------------
生成层擅长"写出一个像样的解释"，裁决层必须回答"这个解释站不站得住"。
两件事混在一起做，模型会顺着自己的叙事走。所以这里只做裁决，不做叙事。

四条纪律
--------
1. **不可证伪的原因不许进裁决**：没有 `refute`（什么观测能推翻它）直接拒。
2. **每条原因必须写复现口径**：数据源 / 窗口 / 入口，缺一即不可裁决。
3. **四值**：SUPPORTED / REFUTED / UNDETERMINED / UNJUDGEABLE；缺数据就是
   UNJUDGEABLE，不假通过（与 plan_accept 的 UNJUDGEABLE 同一口径）。
4. **汇总给排序与残差**，不给一个假装精确的总分。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

ACTIONS = ["plan", "judge", "aggregate", "verdict", "to_pipeline"]

VERDICTS = ("SUPPORTED", "REFUTED", "UNDETERMINED", "UNJUDGEABLE")

_OPS = {
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
}


def _check_all(metrics: Dict[str, Any], conds: List[Dict[str, Any]]) -> tuple:
    """全部条件命中才算 True；任一条件取不到值 → (False, 缺失的键)。"""
    missing: List[str] = []
    for cond in conds or []:
        key = cond.get("key")
        op = cond.get("op", "gt")
        if key not in metrics or metrics.get(key) is None:
            missing.append(str(key))
            continue
        fn = _OPS.get(op)
        if fn is None:
            raise ValueError(f"未知条件运算符 op={op!r}")
        try:
            if not fn(metrics[key], cond.get("value")):
                return False, missing
        except TypeError:
            missing.append(str(key))       # 类型不可比按"没判到"处理，不猜
            return False, missing
    return True, missing


def plan(claim: Optional[Dict[str, Any]] = None, causes: Optional[List[Dict]] = None,
         asof: Optional[str] = None, horizon: Optional[str] = None) -> Dict[str, Any]:
    """把结论和候选原因规范化，并拒绝不可证伪 / 不可复现的条目。"""
    claim = claim or {}
    errs: List[str] = []
    if not claim.get("statement"):
        errs.append("claim.statement 必填（要裁决的那句结论）")
    out: List[Dict[str, Any]] = []
    for i, c in enumerate(causes or []):
        cid = str(c.get("id") or f"c{i + 1}")
        if not c.get("statement"):
            errs.append(f"{cid}: 缺 statement")
        if not (c.get("expect") or []):
            errs.append(f"{cid}: 缺 expect（该原因成立时应当观测到什么）")
        if not (c.get("refute") or []):
            errs.append(f"{cid}: 缺 refute（什么观测能推翻它）——不可证伪的原因不许进裁决")
        rep = c.get("reproducibility") or {}
        for k in ("source", "window", "entry"):
            if not rep.get(k):
                errs.append(f"{cid}: reproducibility.{k} 必填（否则不可复现、不可回溯）")
        out.append({
            "id": cid,
            "statement": c.get("statement"),
            "expect": list(c.get("expect") or []),
            "refute": list(c.get("refute") or []),
            "weight": float(c.get("weight") or 1.0),
            "reproducibility": {"source": rep.get("source"), "window": rep.get("window"),
                                "entry": rep.get("entry"), "asof": rep.get("asof") or asof},
            "check": dict(c.get("check") or {}),   # {"capability","action","params"}
        })
    if errs:
        return {"ok": False, "errors": errs}
    return {"ok": True, "claim": {"statement": claim["statement"], "asof": asof,
                                  "horizon": horizon},
            "causes": out}


def judge(cause: Dict[str, Any], evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """判一条原因。缺数据 → UNJUDGEABLE；命中反证 → REFUTED。"""
    evidence = evidence or {}
    metrics = evidence.get("metrics") or {}
    missing = [str(x) for x in (evidence.get("missing") or [])]
    cid, weight = cause.get("id"), float(cause.get("weight") or 1.0)

    if missing:
        return {"ok": True, "id": cid, "weight": weight, "verdict": "UNJUDGEABLE",
                "reason": "缺数据：" + "、".join(missing), "evidence": evidence}

    ref_hit, m_ref = _check_all(metrics, cause.get("refute") or [])
    if m_ref:
        return {"ok": True, "id": cid, "weight": weight, "verdict": "UNJUDGEABLE",
                "reason": "反证条件取不到值：" + "、".join(m_ref), "evidence": evidence}
    if ref_hit:
        return {"ok": True, "id": cid, "weight": weight, "verdict": "REFUTED",
                "reason": "命中反证条件", "evidence": evidence}

    exp_hit, m_exp = _check_all(metrics, cause.get("expect") or [])
    if m_exp:
        return {"ok": True, "id": cid, "weight": weight, "verdict": "UNJUDGEABLE",
                "reason": "成立条件取不到值：" + "、".join(m_exp), "evidence": evidence}
    if exp_hit:
        return {"ok": True, "id": cid, "weight": weight, "verdict": "SUPPORTED",
                "reason": "成立条件全部命中", "evidence": evidence}
    return {"ok": True, "id": cid, "weight": weight, "verdict": "UNDETERMINED",
            "reason": "既不支持也未证伪", "evidence": evidence}


def aggregate(verdicts: Optional[List[Dict[str, Any]]] = None,
              claim: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """汇总：给排序、支持/反证占比、残差；不给假装精确的总分。"""
    verdicts = list(verdicts or [])
    judged = [v for v in verdicts if v.get("verdict") in ("SUPPORTED", "REFUTED")]
    w = lambda v: float(v.get("weight") or 1.0)  # noqa: E731
    total = sum(w(v) for v in judged)
    sup = sum(w(v) for v in judged if v["verdict"] == "SUPPORTED")
    ref = sum(w(v) for v in judged if v["verdict"] == "REFUTED")

    if total <= 0:
        state, reason = "UNJUDGEABLE", "没有一条原因能被判定（全缺数据或全未定）"
    elif ref / total >= 0.5:
        state, reason = "REFUTED", "反证权重过半，原结论不成立"
    elif ref / total >= 0.3:
        state, reason = "UNDETERMINED", "存在实质反证（≥30% 权重），不足以支持原结论"
    elif sup / total >= 0.6:
        state, reason = "SUPPORTED", "支持权重 ≥ 60%，且反证 < 30%"
    else:
        state, reason = "UNDETERMINED", "支持与反证都不足以定论"

    ranked = sorted(verdicts, key=lambda v: -w(v))
    residuals = [{"id": v.get("id"), "verdict": v.get("verdict"),
                  "reason": v.get("reason")} for v in verdicts
                 if v.get("verdict") in ("UNJUDGEABLE", "UNDETERMINED")]
    return {"ok": True, "claim": claim or {}, "claim_state": state, "reason": reason,
            "support_share": round(sup / total, 4) if total else None,
            "refute_share": round(ref / total, 4) if total else None,
            "ranked": [{"id": v.get("id"), "verdict": v.get("verdict"),
                        "weight": w(v), "reason": v.get("reason")} for v in ranked],
            "residuals": residuals}


def verdict(causes: Optional[List[Dict]] = None,
            evidence_by_cause: Optional[Dict[str, Dict]] = None) -> Dict[str, Any]:
    """一次判完所有原因并汇总：裁决的主入口。"""
    evidence_by_cause = evidence_by_cause or {}
    results = [judge(c, evidence_by_cause.get(c.get("id"))) for c in (causes or [])]
    return aggregate(results)


def to_pipeline(claim: Dict[str, Any], causes: List[Dict], *,
                name: str = "adjudicate", audit_capability: str = "auditor",
                audit_action: str = "full", concurrency: Optional[int] = None) -> Dict[str, Any]:
    """把一次裁决展开成可跑的 pipeline：每条原因一个检查步、同波并行。

    检查步的 capability/action/params 由原因里的 `check` 给出；`verdict` 步读它们的
    结果做判定；`audit` 判不过可回流到 `verdict`（只回退一步，避免反复烧）。
    """
    steps: List[Dict[str, Any]] = []
    for c in causes:
        chk = c.get("check") or {}
        steps.append({
            "name": f"check_{c['id']}",
            "capability": chk.get("capability") or "adjudicate",
            "action": chk.get("action") or "echo",
            "params": dict(chk.get("params") or {}),
            "timeout_s": float(chk.get("timeout_s") or 600),
        })
    steps.append({
        "name": "verdict",
        "capability": "adjudicate",
        "action": "verdict",
        "params": {
            "claim": claim,
            "causes": causes,
            "evidence_by_cause": {
                c["id"]: f"${{steps.check_{c['id']}.result}}" for c in causes
            },
        },
        "depends_on": [f"check_{c['id']}" for c in causes],
    })
    steps.append({
        "name": "audit",
        "capability": audit_capability,
        "action": audit_action,
        "params": {"verdict": "${steps.verdict.result}", "claim": claim},
        "depends_on": ["verdict"],
        "reflow": {"to": "verdict", "on": ["fail", "suspect"], "max_rounds": 1},
    })
    return {"name": name, "description": f"外部裁决：{claim.get('statement', '')}",
            "concurrency": int(concurrency or max(1, len(causes))), "steps": steps}


def register(runtime: Any) -> None:
    runtime.add_handler("adjudicate", "plan", lambda p, c: plan(
        p.get("claim"), p.get("causes"), p.get("asof"), p.get("horizon")))
    runtime.add_handler("adjudicate", "judge", lambda p, c: judge(
        p.get("cause") or {}, p.get("evidence")))
    runtime.add_handler("adjudicate", "aggregate", lambda p, c: aggregate(
        p.get("verdicts"), p.get("claim")))
    runtime.add_handler("adjudicate", "verdict", lambda p, c: verdict(
        p.get("causes"), p.get("evidence_by_cause")))