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

from typing import Any, Dict, List, Optional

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


# ═══════════════════════════════════════════════════════════ 1. 验不过就回灌重修
def refine(plan: Dict[str, Any],
           creator: Any,
           max_rounds: int = 2) -> Dict[str, Any]:
    """验图失败 → 把**结构化错误清单**回灌 creator 重出，最多 `max_rounds` 轮。

    `creator(plan, errors) -> plan`：拿上一版和错误清单，返回新版。清单长这样：
    `["clinical: accept 缺 value（op=gte 必须有阈值）", "pk: 依赖不存在的节点 x"]`——
    具体到节点和规则，弱模型也能照着改；比"重来一次"有效。

    返回 `{ok, plan, rounds, history}`；`rounds` 是实际重出次数（0 表示一次就过）。
    不做无限循环：到顶就返回最后一版与它的问题，让上层决定要不要人工看。
    """
    res = validate(plan)
    history = [{"round": 0, "ok": res["ok"], "errors": res["errors"]}]
    if res["ok"]:
        return {"ok": True, "plan": plan, "rounds": 0, "history": history}
    for i in range(1, max_rounds + 1):
        plan = creator(plan, res["errors"])
        res = validate(plan)
        history.append({"round": i, "ok": res["ok"], "errors": res["errors"]})
        if res["ok"]:
            return {"ok": True, "plan": plan, "rounds": i, "history": history}
    return {"ok": False, "plan": plan, "rounds": max_rounds, "history": history}


# ═══════════════════════════════════════════════════════════ 2. 计划审计（对抗）
def audit(plan: Dict[str, Any]) -> Dict[str, Any]:
    """审 `refute` 是不是真能证伪——只判可观测性与方向，不判真假（无证据）。

    典型毛病：`accept` 和 `refute` 用同一个 key、同一个算子，等于"通过条件"和
    "推翻条件"重合，那条反证永远不会独立成立。这类问题 `validate` 查不出，
    必须单独审一遍。
    """
    problems: List[str] = []
    for n in plan.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        nid = n.get("id")
        acc = n.get("accept") if isinstance(n.get("accept"), dict) else {}
        for r in n.get("refute") or []:
            if not isinstance(r, dict):
                problems.append(f"{nid}: refute 项不是对象")
                continue
            key = r.get("key")
            if not key:
                problems.append(f"{nid}: refute 缺 key")
                continue
            if r.get("op") not in OPS:
                problems.append(f"{nid}: refute.op 非法 {r.get('op')}")
            if acc.get("key") == key and acc.get("op") == r.get("op"):
                problems.append(
                    f"{nid}: refute 与 accept 同 key 同算子（{key} {r.get('op')}），"
                    f"重复条件不构成反证")
    return {"ok": not problems, "problems": problems}


# ═══════════════════════════════════════════════════════════ 3. 多采样 + 验后选优
def score(plan: Dict[str, Any]) -> float:
    """合格计划的打分：并行宽度（省时）+ 带 check 的节点占比（可跑）。

    只在 `validate` 通过的图上用——**先验后选**，否则是在一堆错图里挑"最像对的"。
    """
    nodes = plan.get("nodes") or []
    if not nodes:
        return 0.0
    width = validate(plan).get("parallel_width") or 1
    checked = sum(1 for n in nodes if isinstance(n, dict) and n.get("check")) / len(nodes)
    return round(0.5 * width + 0.5 * checked, 3)


def sample(creator: Any, n: int = 3, goal: str = "") -> Dict[str, Any]:
    """让 planner 出 n 份图，先用 `validate` 淘汰，再按 `score` 选最优。

    `creator(goal, i) -> plan`。不合格的候选保留错误（便于 `refine` 回灌），
    但不参与选优——投票不能替代校验。

    `sample` 只展开一层、选完就结束。要"探过的高分计划再加深一轮"用
    `search()`（接 `frameworks/exploration`，带 UCB 选择与分数回传）。
    """
    cands: List[Dict[str, Any]] = []
    for i in range(n):
        try:
            p = creator(goal, i)
        except Exception as e:                                    # noqa: BLE001
            cands.append({"index": i, "ok": False, "score": None,
                          "errors": [f"{type(e).__name__}: {e}"]})
            continue
        res = validate(p)
        cands.append({"index": i, "ok": res["ok"],
                      "score": score(p) if res["ok"] else None,
                      "errors": res["errors"], "plan": p, "waves": res["waves"]})
    good = [c for c in cands if c["ok"]]
    best = max(good, key=lambda c: c["score"]) if good else None
    return {"ok": best is not None, "best": best, "candidates": cands}


# ═══════════════════════════════════════════════════════════ 4. 计划空间探索（可选）
def search(creator: Any, goal: str = "", *, seed: Optional[Dict[str, Any]] = None,
           breadth: int = 3, depth: int = 2, max_evals: int = 12,
           ucb_c: float = 1.2) -> Dict[str, Any]:
    """在计划空间里探索：**验不过即剪、分数沿父链回传、高分方向再展开一轮**。

    和 `sample()` 的差别：`sample` 出 N 份、选一份就结束，分数不回传、不下钻；
    这里借 `frameworks/exploration` 的 UCB 选择，把已探过且高分的计划再派生
    变体，直到预算/深度用尽或没有候选。

    `creator(goal, i, parent) -> plan` 出计划；只接受两参的 creator 也能跑。
    硬验证器就是本模块自己的 `validate` + `audit`——不合格的候选不进下一层，
    也不参与选优，探索不能替代校验。

    返回同 `frameworks.exploration.search()`：`{ok, best, nodes, stats, budget}`，
    `best.path` 是从种子到最优计划的整条回溯链。
    """
    from .frameworks import exploration as ex

    def evaluate(plan: Any) -> Dict[str, Any]:
        if not isinstance(plan, dict):
            return {"ok": False, "score": 0.0, "reasons": ["计划必须是对象"]}
        res = validate(plan)
        if not res["ok"]:
            return {"ok": False, "score": 0.0, "reasons": list(res["errors"])[:5]}
        bad = audit(plan)
        if not bad["ok"]:
            return {"ok": False, "score": 0.0, "reasons": list(bad["problems"])[:5]}
        return {"ok": True, "score": score(plan), "reasons": []}

    def expand(plan: Any, k: int, node: Dict[str, Any]) -> List[Any]:
        out: List[Any] = []
        for i in range(k):
            try:
                out.append(creator(goal, i, plan))
            except TypeError:
                out.append(creator(goal, i))
            except Exception:                                      # noqa: BLE001
                continue
        return out

    out = ex.search(expand, evaluate,
                    settings={"enabled": True, "breadth": breadth, "depth": depth,
                              "max_evals": max_evals, "ucb_c": ucb_c},
                    root=seed)
    out["triggered_by"] = "plan_graph.search"
    return out