"""通用探索引擎（MCTS 精简版）：**选择 → 扩展 → 评估 → 剪枝 → 回溯**。默认关闭。

为什么放在框架层，而不是某个角色
--------------------------------
探索不是"投资角色"的能力。研究一条策略能不能多赚几个点、一个靶点成不成立、
一段游戏玩法怎么配更好，用的是同一套动作：

    派生候选（扩展）→ 用硬验证器打分（评估）→ 不行的剪掉（剪枝）
    → 把分数沿路径回传（回溯）→ 按 UCB 挑"分数高且还没充分试"的分支再深挖（选择）

所以引擎不认识业务：角色只交出两个函数
`expand(spec, k, node) -> [候选 spec]` 与 `evaluate(spec) -> {ok, score, reasons}`，
试探顺序、预算、剪枝全由这里管。换领域换这两个函数即可，不动引擎。

它和 `plan_graph.sample()` 的区别
---------------------------------
`sample` 是"一次出 N 份、验后选一份"，只展开一层、选完就结束，分数不回传、不下钻。
这里是逐步加深：探过的分支记住访问次数与均值，没探够的高分分支会被再展开一轮。
这就是"能剪枝、能扩展、能回溯"与"best-of-N"的差别。

什么时候打开（默认关）
----------------------
探索要花钱、也可能白探，所以默认 `enabled=False`。两条开法，都要显式：

    {"explore": {"enabled": true, "breadth": 3, "depth": 2, "max_evals": 12}}
    {"explore": {"from_prompt": true}}   # 提示词里出现探索意图就开；这条默认也开着

`from_prompt` 只负责"开"：命中的词记在 `triggered_by=prompt`、`trigger_words` 里，
可审计。**没有 `evaluate` 就绝不假装探索**——`resolve` 会把 `needs` 写清，
`search` 拿不到验证器直接抛错，而不是返回一堆没评分的候选。

预算（数字都在参数里，随时可改，不写死）
----------------------------------------
`max_evals` 硬闸：`evaluate` 调用次数上限（成本按评估次数算，不按 token 猜）；
`timeout_s` 软闸：超时按已探到的结果收口并标 `stopped=timeout`；
`breadth` 每次扩展派生几个候选，`depth` 最多几层，`ucb_c` 探索强度，
`prune_below` 分数低于此值不再往下展开。

结果形状
--------
    {"ok": true, "enabled": true, "best": {...}, "nodes": [...],
     "stats": {evaluations, pruned, nodes, depth_reached, elapsed_s, stopped},
     "triggered_by": "params" | "prompt"}

`nodes` 是扁平清单（每个节点带 parent / visits / value / score / pruned / reasons），
够画树也够审计；`best` 带 `path`（从根到最优的 spec 序列）——回溯路径有据可查。
"""
from __future__ import annotations

import math
import time
from typing import Any, Callable, Dict, List, Optional

#: 默认配置。默认关；开了也先按小预算跑，够用再加。
DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    # 只认手动开关：提示词不自动开（命中词只做提示，不改变 enabled）
    "from_prompt": False,
    "breadth": 3,
    "depth": 2,
    "max_evals": 12,
    # 同一评估重复几次取均值：单次波动大时，一次好运不该变成结论
    "repeat": 1,
    "ucb_c": 1.2,
    "prune_below": None,
    "timeout_s": 300,
}

#: 提示词里出现这些词 = 想探索（只开开关，不替调用方决定怎么探）
TRIGGERS: tuple = (
    "探索", "穷举", "遍历", "扫参", "调参", "试遍", "多试几种", "多试几版",
    "找最优", "最优", "更优", "更好的", "有没有更好", "是不是能更好", "能不能更好",
    "研究一下", "挖一下", "搜索一下", "搜一下", "explore", "search", "best of",
)

#: 允许在参数里改的键（多了就是拼写错，直接报出来，不静默忽略）
_KEYS = set(DEFAULTS)

_INT_BOUNDS = {"breadth": (1, 12), "depth": (1, 6), "max_evals": (1, 500),
               "repeat": (1, 5), "timeout_s": (1, 86400)}
_FLOAT_BOUNDS = {"ucb_c": (0.0, 10.0), "prune_below": (None, None)}


class ExploreError(ValueError):
    """探索参数不合法。"""


def settings(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """合并默认值 + 任务参数。类型/范围不对直接报错——预算写着写着变小是最坑的。"""
    cfg = dict(DEFAULTS)
    if raw is None:
        return cfg
    if not isinstance(raw, dict):
        raise ExploreError(f"explore 必须是对象（当前 {type(raw).__name__}）")
    unknown = set(raw) - _KEYS
    if unknown:
        raise ExploreError(f"explore 里有未知字段 {sorted(unknown)}，可选 {sorted(_KEYS)}")
    for key, value in raw.items():
        if key in _INT_BOUNDS:
            lo, hi = _INT_BOUNDS[key]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ExploreError(f"explore.{key} 必须是整数（当前 {value!r}）")
            if not lo <= value <= hi:
                raise ExploreError(f"explore.{key} 必须在 {lo}..{hi}（当前 {value}）")
        elif key == "ucb_c":
            lo, hi = _FLOAT_BOUNDS["ucb_c"]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ExploreError(f"explore.ucb_c 必须是数字（当前 {value!r}）")
            if not lo <= float(value) <= hi:
                raise ExploreError(f"explore.ucb_c 必须在 {lo}..{hi}（当前 {value}）")
        elif key == "prune_below":
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ExploreError(f"explore.prune_below 必须是数字或 null（当前 {value!r}）")
                value = float(value)
        elif key in ("enabled", "from_prompt"):
            if not isinstance(value, bool):
                raise ExploreError(f"explore.{key} 必须是 true/false（当前 {value!r}）")
        cfg[key] = value
    return cfg


def wants_explore(text: Any) -> List[str]:
    """提示词里命中了哪些探索意图词。返回命中词（去重、保序），没命中返回空列表。"""
    if not isinstance(text, str) or not text:
        return []
    seen: List[str] = []
    for w in TRIGGERS:
        if w in text and w not in seen:
            seen.append(w)
    return seen


def resolve(params: Optional[Dict[str, Any]] = None,
            goal: Any = "") -> Dict[str, Any]:
    """判断这次任务要不要探索，并把"为什么开/为什么不开"写清楚。

    `params["explore"]` 显式 `enabled=true` 优先；否则 `from_prompt`（默认开）
    且 `goal` 命中意图词时打开。都不满足就是关，`reason` 说明缺什么——
    不会出现"看起来探过了其实没探"。
    """
    params = params or {}
    raw = params.get("explore") if isinstance(params, dict) else None
    cfg = settings(raw)
    text = goal or params.get("goal") or params.get("question") or params.get("topic") or ""

    if cfg["enabled"]:
        return {"enabled": True, "triggered_by": "params", "trigger_words": [],
                "settings": cfg, "reason": "任务参数显式开启 explore.enabled"}
    if cfg["from_prompt"]:
        words = wants_explore(text)
        if words:
            return {"enabled": True, "triggered_by": "prompt", "trigger_words": words,
                    "settings": cfg, "reason": f"提示词命中探索意图：{'/'.join(words)}"}
    return {"enabled": False, "triggered_by": None, "trigger_words": [],
            "settings": cfg,
            "reason": "探索默认关闭：要开就写 explore.enabled=true，"
                      "或让提示词出现探索意图（explore.from_prompt=true）",
            "needs": []}


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _node(spec: Any, depth: int, parent: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {"id": "", "spec": spec, "depth": depth, "parent": parent,
            "children": [], "visits": 0, "value": 0.0, "total": 0.0,
            "evaluations": 0, "ok": None, "score": None, "score_std": 0.0,
            "scores": [], "objectives": {}, "pruned": False,
            "expanded": False, "reasons": [], "detail": {}, "expand_error": None,
            # 成功判定不看这些分，只看"有没有回答原问题 / 长出知识"
            "answered": False, "new_facts": 0, "refuted": 0}


def _ucb(node: Dict[str, Any], parent_visits: int, c: float) -> float:
    """UCB1：均值 + c·√(ln N / n)。没探过的节点排最前——先探未知，再深挖高分。"""
    if node["evaluations"] == 0:
        return float("inf")
    if node["visits"] <= 0:
        return node["value"] + c
    return node["value"] + c * math.sqrt(math.log(max(1, parent_visits)) / node["visits"])


def _evaluate(node: Dict[str, Any], evaluate: Callable[[Any], Dict[str, Any]],
              prune_below: Optional[float], repeat: int = 1) -> Dict[str, Any]:
    """跑 `repeat` 次评估并取均值：单次分数波动大时，一次好运不该变成结论。

    `ok` 按多数票；`score` 取均值、`score_std` 记标准差——剪枝与择优都看均值，
    标准差同时留档，便于事后判断"这条分支是不是纯噪声"。
    """
    times = max(1, int(repeat))
    raws: List[Dict[str, Any]] = []
    errors: List[str] = []
    for _ in range(times):
        try:
            raw = evaluate(node["spec"])
        except Exception as e:                                       # noqa: BLE001
            errors.append(f"验证器报错：{type(e).__name__}: {e}")
            continue
        if not isinstance(raw, dict):
            errors.append(f"验证器必须返回对象，当前 {type(raw).__name__}")
            continue
        raws.append(raw)
    if not raws:
        node.update(ok=False, score=0.0, score_std=0.0, scores=[], evaluations=1,
                    pruned=True, reasons=errors[:3] or ["没有取得任何有效评估"])
        return node
    scores: List[float] = []
    for raw in raws:
        try:
            scores.append(float(raw.get("score")))
        except (TypeError, ValueError):
            scores.append(0.0)
    ok_votes = [bool(raw.get("ok", raw.get("score") is not None)) for raw in raws]
    ok = sum(ok_votes) * 2 > len(ok_votes)
    mean = sum(scores) / len(scores)
    std = (sum((x - mean) ** 2 for x in scores) / len(scores)) ** 0.5
    reasons: List[str] = []
    for raw in raws:
        r = raw.get("reasons") or []
        if isinstance(r, str):
            r = [r]
        reasons.extend(r)
    if errors:
        reasons = errors[:2] + reasons
    objectives: Dict[str, float] = {}
    for raw in raws:
        obj = raw.get("objectives")
        if isinstance(obj, dict):
            objectives = {str(k): float(v) for k, v in obj.items()
                          if isinstance(v, (int, float))}
    pruned = (not ok) or (prune_below is not None and mean < prune_below)
    detail = raws[-1].get("detail", raws[-1].get("details"))
    if not isinstance(detail, dict):
        detail = {"value": detail} if detail is not None else {}
    node.update(ok=bool(ok), score=mean, score_std=std, scores=[round(x, 4) for x in scores],
                objectives=objectives, pruned=bool(pruned), evaluations=times,
                reasons=reasons[:5], detail=dict(detail),
                answered=any(bool(r.get("answered")) for r in raws),
                new_facts=max([_as_int(r.get("new_facts")) for r in raws] or [0]),
                refuted=max([_as_int(r.get("refuted")) for r in raws] or [0]))
    return node


def _pareto(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """不可支配解集（目标全部按"越大越好"处理，调用方负责把回撤取负）。

    单标量 best 会把"高收益高回撤"与"低收益低回撤"折成一个数，折完就丢信息；
    Pareto 把两者都留着，交给调用方按约束裁。
    """
    cands = [n for n in nodes
             if n["evaluations"] and n["ok"] and not n["pruned"] and n.get("objectives")]
    out: List[Dict[str, Any]] = []
    for n in cands:
        dominated = False
        for m in cands:
            if m is n:
                continue
            keys = set(n["objectives"]) & set(m["objectives"])
            if not keys:
                continue
            better_eq = all(m["objectives"][k] >= n["objectives"][k] for k in keys)
            strictly = any(m["objectives"][k] > n["objectives"][k] for k in keys)
            if better_eq and strictly:
                dominated = True
                break
        if not dominated:
            out.append(n)
    # 同一份 spec 可能经不同路径反复到达：前沿里只留一份，按 objectives 去重
    seen, uniq = set(), []
    for n in out:
        key = repr(sorted((k, round(v, 6)) for k, v in (n.get("objectives") or {}).items()))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(n)
    return uniq


def _backprop(node: Dict[str, Any]) -> None:
    """把这次评估的分数沿父链回传：父节点记访问数，均值靠 total/visits 算。"""
    cur: Optional[Dict[str, Any]] = node
    while cur is not None:
        cur["visits"] += 1
        cur["total"] += float(node["score"] or 0.0)
        cur["value"] = cur["total"] / cur["visits"]
        cur = cur["parent"]


def _pick(frontier: List[Dict[str, Any]], c: float) -> Dict[str, Any]:
    """从待展开清单里挑下一个：没评过的优先，其余按 UCB（相对其父的访问数）。"""
    return max(frontier, key=lambda n: _ucb(n, (n["parent"] or {}).get("visits") or 1, c))


def _path(node: Dict[str, Any]) -> List[Any]:
    out = []
    cur: Optional[Dict[str, Any]] = node
    while cur is not None:
        out.append(cur["spec"])
        cur = cur["parent"]
    return list(reversed(out))


def _summary(node: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": node["id"], "depth": node["depth"],
            "parent": node["parent"]["id"] if node["parent"] else None,
            "visits": node["visits"], "value": round(node["value"], 4),
            "score": round(float(node["score"]), 4) if node["score"] is not None else None,
            "ok": node["ok"], "pruned": node["pruned"], "expanded": node["expanded"],
            "evaluations": node["evaluations"],
            "score_std": round(float(node.get("score_std") or 0.0), 4),
            "objectives": dict(node.get("objectives") or {}),
            "reasons": list(node["reasons"]),
            "detail": dict(node.get("detail") or {}),
            "answered": node.get("answered", False),
            "new_facts": node.get("new_facts", 0),
            "refuted": node.get("refuted", 0),
            "expand_error": node["expand_error"], "spec": node["spec"]}


def search(expand: Callable[[Any, int, Dict[str, Any]], List[Any]],
           evaluate: Callable[[Any], Dict[str, Any]],
           settings: Optional[Dict[str, Any]] = None,
           root: Any = None,
           contract: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """跑一轮探索。`expand(spec, k, node)` 派生候选，`evaluate(spec)` 给硬评分。

    - **选择**：从待展开表里按 UCB 挑（没探过的优先）；
    - **扩展**：调 `expand` 派生 ≤`breadth` 个候选；
    - **评估**：每个候选调一次 `evaluate`，拿 `{ok, score, reasons}`；
    - **剪枝**：`ok=False` 或 `score < prune_below` 的不再往下展开；
    - **回溯**：分数沿父链回传，父节点访问数与均值随之更新；
    - 预算/超时到点就收口，`stopped` 写明原因，不硬跑。

    没有 `expand`/`evaluate` 直接抛 `ExploreError`——不假装探索过。
    """
    if not callable(expand) or not callable(evaluate):
        raise ExploreError("探索需要两个函数：expand(spec, k, node) 与 evaluate(spec)")
    # 契约没通过就不许开探索：目标还只是对象名时，跑出来的任何结果都不算回答
    if contract is not None and not contract.get("ok"):
        raise ExploreError("目标契约未通过，不许开探索：" + "；".join(
            str(n.get("question") or n) for n in (contract.get("needs") or [])))
    # 传进来的可能只是部分字段（调用方只改一两个预算），一律与默认值合并后再校验
    cfg = globals()["settings"](settings)
    breadth, depth = int(cfg["breadth"]), int(cfg["depth"])
    max_evals, c = int(cfg["max_evals"]), float(cfg["ucb_c"])
    # `repeat` 也是一次评估的成本：不能因为一次 child 要重复 5 次就超掉硬预算。
    repeat = max(1, min(int(cfg.get("repeat") or 1), max_evals))
    prune_below, timeout_s = cfg.get("prune_below"), cfg.get("timeout_s")

    t0 = time.monotonic()
    root_node = _node(root, 0, None)
    nodes: List[Dict[str, Any]] = [root_node]
    frontier: List[Dict[str, Any]] = []
    evals = pruned = 0
    stopped: Optional[str] = None

    if root is not None:
        root_node.update(id="n0")
        _evaluate(root_node, evaluate, prune_below, repeat)
        evals += repeat
        _backprop(root_node)
        if root_node["pruned"]:
            pruned += 1
        elif depth > 0:
            frontier.append(root_node)
    else:
        root_node.update(id="n0", expanded=False)
        frontier.append(root_node)

    while frontier and evals < max_evals:
        if timeout_s and (time.monotonic() - t0) > timeout_s:
            stopped = "timeout"
            break
        parent = _pick(frontier, c)
        frontier.remove(parent)
        parent["expanded"] = True
        try:
            specs = list(expand(parent["spec"], breadth, parent) or [])
        except Exception as e:                                     # noqa: BLE001
            parent["expand_error"] = f"{type(e).__name__}: {e}"
            specs = []
        made = 0
        for spec in specs[:breadth]:
            # 一次 child 评估会消耗 repeat 次 evaluate；剩余预算不够
            # 一整组时直接收口，不能先跑再让 stats 超过 max_evals。
            if evals + repeat > max_evals:
                stopped = "budget"
                break
            child = _node(spec, parent["depth"] + 1, parent)
            child["id"] = f"n{len(nodes)}"
            nodes.append(child)
            parent["children"].append(child)
            _evaluate(child, evaluate, prune_below, repeat)
            evals += repeat
            made += 1
            _backprop(child)
            if child["pruned"]:
                pruned += 1
            elif child["depth"] < depth:
                frontier.append(child)
        if made == 0 and not parent["children"]:
            stopped = stopped or "no_candidates"

    scored = [n for n in nodes if n["evaluations"] and n["ok"] and not n["pruned"]]
    best_node = max(scored, key=lambda n: (n["score"], -n["depth"])) if scored else None
    best = None
    if best_node is not None:
        best = {"spec": best_node["spec"], "score": round(float(best_node["score"]), 4),
                "depth": best_node["depth"], "id": best_node["id"],
                "path": _path(best_node), "reasons": list(best_node["reasons"])}
    answered_nodes = [n for n in nodes if n.get("answered")]
    new_facts = sum(int(n.get("new_facts") or 0) for n in nodes)
    refuted = sum(int(n.get("refuted") or 0) for n in nodes)
    if answered_nodes or refuted:
        verdict = "answered_question"
    elif new_facts:
        verdict = "new_knowledge"
    else:
        verdict = "no_gain"
    success = {"answered": bool(answered_nodes or refuted),
               "answered_nodes": [n["id"] for n in answered_nodes],
               "new_facts": new_facts, "refuted": refuted, "verdict": verdict,
               "note": "成功＝回答原问题或长了知识；ok/score 只说明算过一遍，不算完成"}
    return {
        "ok": best is not None,
        "success": success,
        "enabled": True,
        "best": best,
        "nodes": [_summary(n) for n in nodes],
        "stats": {"evaluations": evals, "pruned": pruned, "nodes": len(nodes),
                  "depth_reached": max((n["depth"] for n in nodes), default=0),
                  "elapsed_s": round(time.monotonic() - t0, 3),
                  "stopped": stopped or ("budget" if evals >= max_evals else "exhausted")},
        "pareto": [{"id": n["id"], "score": round(float(n["score"]), 4),
                    "objectives": dict(n.get("objectives") or {}),
                    "score_std": round(float(n.get("score_std") or 0.0), 4),
                    "spec": n["spec"]} for n in _pareto(nodes)],
        "budget": {k: cfg[k] for k in ("breadth", "depth", "max_evals", "repeat", "ucb_c",
                                       "prune_below", "timeout_s")},
    }


def format_tree(result: Dict[str, Any], limit: int = 40) -> str:
    """把结果画成缩进文本，便于贴到报告/日志里（默认最多 40 行）。"""
    nodes = result.get("nodes") or []
    by_id = {n["id"]: n for n in nodes}
    kids: Dict[Optional[str], List[Dict[str, Any]]] = {}
    for n in nodes:
        kids.setdefault(n["parent"], []).append(n)

    lines: List[str] = []

    def walk(nid: Optional[str], level: int, mark_best: Optional[str]) -> None:
        for n in kids.get(nid) or []:
            if len(lines) >= limit:
                return
            flag = "★" if n["id"] == mark_best else ("剪" if n["pruned"] else " ")
            score = n["score"] if n["score"] is not None else "-"
            lines.append(f"{'  ' * level}{flag} {n['id']} score={score} "
                         f"visits={n['visits']} {str(n['spec'])[:60]}")
            walk(n["id"], level + 1, mark_best)

    best_id = (result.get("best") or {}).get("id")
    walk(None, 0, best_id)
    st = result.get("stats") or {}
    lines.append(f"— 评估 {st.get('evaluations')} 次 / 剪枝 {st.get('pruned')} 个 / "
                 f"深 {st.get('depth_reached')} 层 / 收口 {st.get('stopped')}")
    return "\n".join(lines)