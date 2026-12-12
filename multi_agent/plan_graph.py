"""模型产出的计划图（DAG）+ 它的规约：验过才允许执行。

分工只有一句话：**模型写图，框架验图。**

模型不决定"要几张票"之外的任何执行细节，它只输出一张 JSON：

    {
      "goal": "...",
      "nodes": [
        {"id": "target", "question": "靶点是否成立",
         "produces": "target_evidence",
         "accept": {"key": "literature_hits", "op": "gte", "value": 2},
         "refute": [{"key": "onco_grade", "op": "lt", "value": "C"}],
         "reproducibility": {"source": "pubmed", "window": "近5年", "asof": "2026-12-11"},
         "blocked_by": []}
      ]
    }

框架在这里做四件事，任一条不过就拒收（不是警告，是拒收）：
1. **结构**：id 唯一、依赖存在、无自依赖、无环；
2. **验收可判定**：`accept` 必须是 指标+算子+阈值，或一条 `expr` 规则；含"合理/充分"这类模糊词直接退回；
3. **可证伪**：每节点必须有非空 `refute`（什么观测能推翻它）；
4. **可复现**：`reproducibility` 要有 source 与 window，判定结果才可回溯。

验完输出三样东西给执行层：`topo`（执行顺序）、`waves`（可并行的分层）、`leaves`（收口节点）。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

#: 出现即退回——这些词不可判定，留着就等于没验收标准
VAGUE = ("合理", "充分", "较好", "适当", "尽可能", "大概", "也许",
         "差不多", "良好", "不错", "优秀")

#: 可判定的算子
OPS = {"gt", "gte", "lt", "lte", "eq", "ne", "in", "exists", "contains"}


def _accept_errors(node_id: str, accept: Any, errors: List[str]) -> None:
    if not isinstance(accept, dict):
        errors.append(f"{node_id}: accept 必须是对象（指标+算子+阈值，或 expr）")
        return
    if accept.get("expr"):
        if not str(accept["expr"]).strip():
            errors.append(f"{node_id}: accept.expr 为空")
        return
    key = accept.get("key") or accept.get("metric")
    op = accept.get("op")
    if not key:
        errors.append(f"{node_id}: accept 缺 key/metric")
    if op not in OPS:
        errors.append(f"{node_id}: accept.op 必须是 {sorted(OPS)} 之一")
    if op not in ("exists", "ne") and "value" not in accept:
        errors.append(f"{node_id}: accept 缺 value（op={op} 必须有阈值）")


def validate(plan: Dict[str, Any]) -> Dict[str, Any]:
    """验图。返回 `{ok, errors, waves, topo, leaves, parallel_width}`。"""
    errors: List[str] = []
    nodes = plan.get("nodes") if isinstance(plan, dict) else None
    if not isinstance(nodes, list) or not nodes:
        return {"ok": False, "errors": ["nodes 不能为空"], "waves": [],
                "topo": [], "leaves": [], "parallel_width": 0}

    index: Dict[str, Dict[str, Any]] = {}
    for i, n in enumerate(nodes):
        if not isinstance(n, dict):
            errors.append(f"nodes[{i}] 不是对象")
            continue
        nid = str(n.get("id") or "").strip()
        if not nid:
            errors.append(f"nodes[{i}] 缺 id")
            continue
        if nid in index:
            errors.append(f"id 重复: {nid}")
            continue
        index[nid] = n
        text = str(n.get("question") or n.get("produces") or "")
        if not text:
            errors.append(f"{nid}: 缺 question/produces（这节点要产出什么）")
        for w in VAGUE:
            if w in text:
                errors.append(f"{nid}: 描述含模糊词「{w}」——不可判定，改成可数/可跑的判据")
                break
        _accept_errors(nid, n.get("accept"), errors)
        refute = n.get("refute")
        if not isinstance(refute, (list, tuple)) or not refute:
            errors.append(f"{nid}: 缺 refute（可观测的证伪条件，至少一条）")
        rep = n.get("reproducibility") or {}
        if not (isinstance(rep, dict) and rep.get("source") and rep.get("window")):
            errors.append(f"{nid}: 缺 reproducibility.source / window（可复现才有得核）")

    deps: Dict[str, List[str]] = {}
    for nid, n in index.items():
        raw = n.get("blocked_by") or n.get("depends_on") or []
        if not isinstance(raw, (list, tuple)):
            errors.append(f"{nid}: blocked_by 必须是列表")
            raw = []
        clean: List[str] = []
        for d in raw:
            d = str(d).strip()
            if d == nid:
                errors.append(f"{nid}: 自依赖")
            elif d not in index:
                errors.append(f"{nid}: 依赖不存在的节点 {d}")
            else:
                clean.append(d)
        deps[nid] = clean

    # 分层（同时也做环检测）：某层为空但还有剩余 = 成环
    waves: List[List[str]] = []
    remaining = set(deps)
    done: set = set()
    while remaining:
        layer = sorted(x for x in remaining if not (set(deps[x]) - done))
        if not layer:
            errors.append("依赖成环: " + ", ".join(sorted(remaining)))
            break
        waves.append(layer)
        done |= set(layer)
        remaining -= set(layer)

    if errors:
        return {"ok": False, "errors": errors, "waves": waves,
                "topo": [x for w in waves for x in w], "leaves": [],
                "parallel_width": 0}

    topo = [x for w in waves for x in w]
    leaves = [x for x in index if not any(x in deps[y] for y in index)]
    return {"ok": True, "errors": [], "waves": waves, "topo": topo,
            "leaves": leaves,
            "parallel_width": max((len(w) for w in waves), default=0)}


def to_pipeline(plan: Dict[str, Any], *, verified: Optional[Dict[str, Any]] = None
                ) -> Dict[str, Any]:
    """验过的图 → 执行层能直接吃的 steps（含 depends_on 与 accept）。

    未验的图不给转：`ok=False` 原样带回错误，避免把不合格的计划送进执行。
    """
    res = verified or validate(plan)
    if not res.get("ok"):
        return {"ok": False, "errors": res.get("errors"), "steps": []}
    steps = []
    for n in plan["nodes"]:
        steps.append({
            "name": n["id"],
            "question": n.get("question") or n.get("produces"),
            "produces": n.get("produces") or n["id"],
            "depends_on": list(n.get("blocked_by") or n.get("depends_on") or []),
            "accept": n.get("accept"),
            "refute": n.get("refute"),
            "check": n.get("check"),
        })
    return {"ok": True, "steps": steps, "waves": res["waves"],
            "topo": res["topo"], "leaves": res["leaves"]}