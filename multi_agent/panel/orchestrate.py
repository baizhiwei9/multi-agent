"""无模板编排：把目标拆成经 plan_graph 校验的 DAG，按能力目录派活，再统一归并。

模板仍然走原来的“直接派给经理”，这里只处理**没有模板**的目标，流程对齐
Orca 的拆单逻辑：拆 → 验 → 派（按依赖波次）→ 收 → 归并。

能力目录同时吸收两类来源：
- profile 里登记的角色（模型、动作、部署校验、自我上报 want_to_do/can_do）；
- Hub 上在线 Agent 实测注册的角色/动作/模型/并发槽位与自我上报。

硬约束：
- 模型只负责“写图”，`plan_graph.validate` 负责“验图”，验不过不执行；
- 规划节点必须能映射到目录里**真实可派**的 capability/action；
- 规划档模型不可用（未配置/降级）时退回单节点确定性计划并明确标注，
  不伪造一个多节点计划；模型给了 JSON 但结构/能力不合法则拒收。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..integrations import llm
from ..plan_graph import validate as validate_plan

MAX_NODES = 12
MAX_WAVES = 8
MAX_WIDTH = 8

Planner = Callable[[str, str], Dict[str, Any]]


def _as_list(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _dedupe(items: List[str]) -> List[str]:
    out: List[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def build_catalog(profile: Any, live_agents: Optional[List[Dict[str, Any]]] = None
                  ) -> List[Dict[str, Any]]:
    """把 profile 与 Hub 在线 Agent 合成可派能力目录。

    角色自我上报（want_to_do/can_do）只做选人/规划参考，不增加可派动作；
    真正可派仍以 profile.actions 或在线 Agent 注册的 roles[].actions 为准。
    """
    live = list(live_agents or [])
    by_agent: Dict[str, List[Dict[str, Any]]] = {}
    for a in live:
        by_agent.setdefault(str(a.get("agent_id") or ""), []).append(a)

    def live_info(agent_id: str = "",
                  agents: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if agents is None:
            agents = by_agent.get(agent_id) or []
        alive = [a for a in agents if a.get("alive")]
        models = _dedupe([str(m) for a in alive for m in (a.get("models") or []) if m])
        slots = sum(int(a.get("slots") or 1) for a in alive)
        in_use = sum(int(a.get("in_use") or 0) for a in alive)
        return {
            "registered": bool(agents),
            "alive": bool(alive),
            "model": next((str(a.get("model") or "") for a in alive
                           if a.get("model")), ""),
            "model_kind": next((str(a.get("model_kind") or "") for a in alive
                                if a.get("model_kind")), ""),
            "models": models,
            "slots": slots,
            "in_use": in_use,
            "available_slots": max(0, slots - in_use),
            "live_agent_ids": [str(a.get("agent_id") or "") for a in agents],
        }

    catalog: List[Dict[str, Any]] = []
    seen_pairs = set()

    for role in getattr(profile, "roles", {}).values():
        dep = profile.deployable(role)
        model = dep.get("model") or {}
        if role.agent:
            role_agents = by_agent.get(role.agent, [])
        else:
            role_agents = [
                a for a in live
                if any(str(lr.get("name") or "") == role.name
                       for lr in (a.get("roles") or []))
            ]
        li = live_info(role.agent, role_agents)
        # 在线 Agent 上同名角色注册的 actions / 自报，补充进目录（交集之外仍以
        # profile 可派动作与在线 handler 是否支持为准，在 dispatch 时再校验）。
        live_role_updates: List[Dict[str, Any]] = []
        for a in role_agents:
            for lr in a.get("roles") or []:
                if str(lr.get("name") or "") == role.name:
                    live_role_updates.append(lr)
        live_actions: List[str] = []
        live_want: List[str] = []
        live_can: List[str] = []
        for lr in live_role_updates:
            live_actions += _as_list(lr.get("actions"))
            live_want += _as_list(lr.get("want_to_do"))
            live_can += _as_list(lr.get("can_do"))
        actions = list(role.actions)
        for action in actions:
            seen_pairs.add((role.name, action))
            catalog.append({
                "role": role.name,
                "title": role.title or role.name,
                "description": role.description,
                "agent_id": role.agent,
                "agent_title": (profile.agents.get(role.agent).title
                                if role.agent in profile.agents else ""),
                "actions": actions,
                "action": action,
                "model": model.get("model") or li.get("model") or "",
                "model_kind": model.get("kind") or li.get("model_kind") or "",
                "model_key": model.get("key") or "",
                "models": li.get("models") or [],
                "slots": li.get("slots", 0),
                "in_use": li.get("in_use", 0),
                "available_slots": li.get("available_slots", 0),
                "want_to_do": _dedupe(list(role.want_to_do) + live_want),
                "can_do": _dedupe(list(role.can_do) + live_can),
                "profile_defined": True,
                "deployable": bool(dep.get("ok")),
                "reason": dep.get("reason") or "",
                "live": li,
                "live_actions": _dedupe(live_actions),
            })

    # Hub 上存在但 profile 未登记的角色：仍作为候选列出来；是否可派由在线
    # handler 支持决定（提交时按 capability/action 路由）。
    live_roles: Dict[str, Dict[str, Any]] = {}
    for a in live:
        if not a.get("alive"):
            continue
        for lr in a.get("roles") or []:
            name = str(lr.get("name") or "").strip()
            if not name:
                continue
            entry = live_roles.setdefault(name, {
                "actions": [], "want_to_do": [], "can_do": [],
                "agent_ids": [], "models": [], "slots": 0, "in_use": 0,
            })
            entry["actions"] += _as_list(lr.get("actions"))
            entry["want_to_do"] += _as_list(lr.get("want_to_do"))
            entry["can_do"] += _as_list(lr.get("can_do"))
            entry["agent_ids"].append(str(a.get("agent_id") or ""))
            entry["models"] += [str(m) for m in (a.get("models") or []) if m]
            if a.get("model"):
                entry["models"].append(str(a["model"]))
            entry["slots"] += int(a.get("slots") or 1)
            entry["in_use"] += int(a.get("in_use") or 0)
    for name, entry in live_roles.items():
        company_prefix = (str(getattr(profile, "name", "") or "") + "/"
                          if str(getattr(profile, "kind", "") or "") in ("company", "park")
                          else "")
        if company_prefix and not name.startswith(company_prefix):
            # 公司/部门专属入口不能把别的公司的在线角色吸进自己的能力目录；
            # 跨公司任务只能从园区公共入口（先选公司/部门）派。
            continue
        role_obj = getattr(profile, "roles", {}).get(name)
        if role_obj is not None:
            continue
        actions = _dedupe(entry["actions"])
        models = _dedupe(entry["models"])
        for action in actions:
            if (name, action) in seen_pairs:
                continue
            seen_pairs.add((name, action))
            catalog.append({
                "role": name, "title": name, "description": "",
                "agent_id": entry["agent_ids"][0] if entry["agent_ids"] else "",
                "agent_title": "", "actions": actions, "action": action,
                "model": models[0] if models else "", "model_kind": "",
                "model_key": "", "models": models,
                "slots": entry["slots"], "in_use": entry["in_use"],
                "available_slots": max(0, entry["slots"] - entry["in_use"]),
                "want_to_do": _dedupe(entry["want_to_do"]),
                "can_do": _dedupe(entry["can_do"]),
                "profile_defined": False, "deployable": True, "reason": "",
                "live": {"registered": True, "alive": True,
                         "live_agent_ids": _dedupe(entry["agent_ids"])},
                "live_actions": actions,
            })
    return catalog


def dispatchable_catalog(catalog: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [c for c in catalog if c.get("deployable") and c.get("action")]


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(raw[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


def _default_planner(prompt: str, system: str) -> Dict[str, Any]:
    return llm.chat({"profile": "planner", "system": system, "prompt": prompt,
                     "caller": "panel.orchestrate.plan"})


def _default_merger(prompt: str, system: str) -> Dict[str, Any]:
    return llm.chat({"profile": "detective_fast", "system": system, "prompt": prompt,
                     "caller": "panel.orchestrate.merge"})


def _catalog_for_prompt(catalog: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows = []
    for c in dispatchable_catalog(catalog):
        rows.append({
            "capability": c["role"], "action": c["action"],
            "model": c.get("model") or "", "model_kind": c.get("model_kind") or "",
            "agent_id": c.get("agent_id") or "",
            "slots": c.get("slots", 0),
            "available_slots": c.get("available_slots", 0),
            "want_to_do": c.get("want_to_do") or [],
            "can_do": c.get("can_do") or [],
            "description": c.get("description") or "",
            "title": c.get("title") or "",
        })
    return rows


def _cap_tail(capability: Any) -> str:
    return str(capability or "").rsplit("/", 1)[-1]


PARSER_SYSTEM = """你是任务编排规划器。只输出一个 JSON 对象，不要解释、不要 markdown 代码块。

只输出下面这些字段（服务端会自动补验收/反证/可复现字段，别再输出它们）：
{"goal": "...", "nodes": [
  {"id": "唯一短id", "capability": "能力目录里的 capability",
   "action": "该能力下可用的 action", "params": {}, "blocked_by": ["依赖节点id"]}
]}

硬规则：
1. 只能从给定能力目录里选择 capability/action，不能编造。
2. 依赖只能引用已有节点，不能成环；无依赖的节点会并行执行。
3. 节点数不超过 12，最多 8 层依赖，单层不超过 8 个。
4. params 写该能力/动作真正需要的参数；并行节点依赖为空，收口节点依赖前面节点。
5. 只输出 JSON，node 只保留 id/capability/action/params/blocked_by，不要写 question、produces、accept、refute、reproducibility、check。
"""


def _single_node_plan(goal: str, catalog: List[Dict[str, Any]]) -> Dict[str, Any]:
    entries = dispatchable_catalog(catalog)
    if not entries:
        return {"goal": goal, "nodes": []}
    # 从目标里找与角色名/标题/自报能力重合最多的条目；无命中取第一个。
    text = goal.lower()
    best = entries[0]
    best_score = -1
    for e in entries:
        words = [e.get("role", ""), e.get("title", ""), e.get("action", "")]
        words += e.get("want_to_do") or []
        words += e.get("can_do") or []
        score = 0
        for w in words:
            w = str(w).strip().lower()
            if w and w in text:
                score += max(1, len(w))
        # 有空闲槽位的略优先
        if e.get("available_slots", 0) > 0:
            score += 0.5
        if score > best_score:
            best_score = score
            best = e
    return {
        "goal": goal,
        "nodes": [{
            "id": "task",
            "question": f"完成目标并产出结果：{goal}",
            "produces": "final_result",
            "capability": best["role"],
            "action": best["action"],
            "params": {"goal": goal, "source": "panel.orchestrate"},
            "blocked_by": [],
            "accept": {"key": "node_status", "op": "eq", "value": "succeeded"},
            "refute": [{"key": "node_status", "op": "eq", "value": "failed"}],
            "reproducibility": {"source": "hub-task", "window": "本次编排运行"},
            "check": {"capability": best["role"], "action": best["action"],
                      "params": {"goal": goal}},
        }],
    }


def _normalize_plan(plan: Dict[str, Any], catalog: List[Dict[str, Any]]
                    ) -> Tuple[Dict[str, Any], List[str]]:
    """补齐可判定的通用验收/反证/可复现字段，并校验能力映射。"""
    errors: List[str] = []
    nodes = plan.get("nodes") if isinstance(plan, dict) else None
    if not isinstance(nodes, list):
        return plan, ["nodes 必须是列表"]
    out_nodes: List[Dict[str, Any]] = []
    for raw in nodes:
        if not isinstance(raw, dict):
            errors.append("节点必须是对象")
            continue
        node = dict(raw)
        node["accept"] = node.get("accept") or {
            "key": "node_status", "op": "eq", "value": "succeeded"}
        node["refute"] = node.get("refute") or [
            {"key": "node_status", "op": "eq", "value": "failed"}]
        node["reproducibility"] = node.get("reproducibility") or {
            "source": "hub-task", "window": "本次编排运行"}
        node["blocked_by"] = list(node.get("blocked_by") or node.get("depends_on") or [])
        node.setdefault("params", {})
        if not isinstance(node.get("params"), dict):
            errors.append(f"{node.get('id') or '?'}: params 必须是对象")
            node["params"] = {}
        cap, act = str(node.get("capability") or "").strip(), str(
            node.get("action") or "").strip()
        nid = str(node.get("id") or "?")
        if not cap or not act:
            # 规划模型漏填时用目录匹配补；仍找不到则报错。
            matched = _match_entry(
                f"{node.get('question') or ''} {node.get('produces') or ''}", catalog)
            if matched:
                cap, act = matched["role"], matched["action"]
                node["capability"], node["action"] = cap, act
            else:
                errors.append(f"{nid}: 未指定 capability/action，且目录无匹配")
        else:
            pairs = {(c["role"], c["action"])
                     for c in dispatchable_catalog(catalog)}
            if (cap, act) not in pairs:
                errors.append(
                    f"{nid}: 能力目录里没有可派的 {cap}/{act}（可选："
                    f"{sorted({p[0] + '/' + p[1] for p in pairs})[:20]}）")
        node["produces"] = str(node.get("produces") or f"{nid}_result")
        if not str(node.get("question") or "").strip():
            node["question"] = (f"执行 {cap}/{act} 并产出 {node['produces']}"
                                if cap and act else f"产出 {node['produces']}")
        check = node.get("check")
        if not isinstance(check, dict) or not check:
            node["check"] = {"capability": cap, "action": act,
                             "params": dict(node.get("params") or {})}
        out_nodes.append(node)
    out = dict(plan or {})
    out["nodes"] = out_nodes
    return out, errors


def _match_entry(text: str, catalog: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    text_l = str(text or "").lower()
    best, best_score = None, 0
    for e in dispatchable_catalog(catalog):
        score = 0
        words = [e["role"], e.get("title", ""), e["action"]]
        words += e.get("want_to_do") or []
        words += e.get("can_do") or []
        for w in words:
            w = str(w).strip().lower()
            if w and w in text_l:
                score += max(1, len(w))
        if score > best_score:
            best, best_score = e, score
    return best


def _plan_limits(plan: Dict[str, Any], checked: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    nodes = plan.get("nodes") or []
    if len(nodes) > MAX_NODES:
        errors.append(f"节点数 {len(nodes)} 超过上限 {MAX_NODES}")
    waves = checked.get("waves") or []
    if each_too_many := [len(w) for w in waves if len(w) > MAX_WIDTH]:
        errors.append(f"并行层宽度 {max(each_too_many)} 超过上限 {MAX_WIDTH}")
    if len(waves) > MAX_WAVES:
        errors.append(f"依赖层数 {len(waves)} 超过上限 {MAX_WAVES}")
    return errors


def split_goal(goal: str, catalog: List[Dict[str, Any]],
               planner: Optional[Planner] = None, *,
               max_refine: int = 1) -> Dict[str, Any]:
    """无模板拆单：调规划档 → 校验 DAG → 失败把错误回灌重修一次。

    返回 `{ok, plan, verified, source, degraded, reason, errors}`。
    `source` 为 `llm` / `fallback_single_node` / `invalid`。
    """
    goal = str(goal or "").strip()
    if not goal:
        return {"ok": False, "code": "bad_request", "error": "goal 不能为空",
                "errors": ["goal 不能为空"], "plan": None}
    entries = dispatchable_catalog(catalog)
    if not entries:
        return {"ok": False, "code": "no_capability",
                "error": "能力目录里没有可派角色/动作",
                "errors": ["能力目录里没有可派角色/动作"], "plan": None}

    plan_fn = planner or _default_planner
    prompt = (
        f"用户目标：{goal}\n\n"
        f"可用能力目录（JSON，每项是一个可派 capability/action）：\n"
        f"{json.dumps(_catalog_for_prompt(catalog), ensure_ascii=False)}\n\n"
        "请输出任务 DAG JSON。"
    )
    history: List[Dict[str, Any]] = []
    last_plan: Optional[Dict[str, Any]] = None
    last_errors: List[str] = []
    degraded_reason = ""
    for attempt in range(max_refine + 1):
        try:
            res = plan_fn(prompt, PARSER_SYSTEM)
        except Exception as e:  # noqa: BLE001 - 规划接口失败走降级
            res = {"ok": False, "degraded": True, "reason": f"{type(e).__name__}: {e}"}
        if not isinstance(res, dict):
            res = {"ok": True, "text": str(res)}
        text = str(res.get("text") or res.get("content") or "")
        if not res.get("ok") or res.get("degraded") or not text.strip():
            degraded_reason = str(res.get("reason") or "规划模型不可用")
            break
        parsed = _extract_json(text)
        if parsed is None:
            degraded_reason = "规划模型输出不是合法 JSON"
            last_errors = [degraded_reason]
            history.append({"attempt": attempt, "ok": False, "errors": last_errors})
            if attempt < max_refine:
                prompt = (f"用户目标：{goal}\n\n"
                          f"可用能力目录（JSON）：\n"
                          f"{json.dumps(_catalog_for_prompt(catalog), ensure_ascii=False)}\n\n"
                          "你上一次输出不是合法 JSON，请只输出一个 JSON 对象。")
                continue
            break
        parsed.setdefault("goal", goal)
        normalized, norm_errors = _normalize_plan(parsed, catalog)
        checked = validate_plan(normalized)
        errors = list(norm_errors) + list(checked.get("errors") or [])
        if checked.get("ok"):
            errors += _plan_limits(normalized, checked)
        if not errors and checked.get("ok"):
            return {"ok": True, "plan": normalized, "verified": checked,
                    "source": "llm", "degraded": False, "reason": "",
                    "errors": [], "history": history + [
                        {"attempt": attempt, "ok": True, "errors": []}]}
        last_plan, last_errors = normalized, errors
        history.append({"attempt": attempt, "ok": False, "errors": errors})
        if attempt < max_refine:
            prompt = (
                f"用户目标：{goal}\n\n"
                f"可用能力目录（JSON）：\n"
                f"{json.dumps(_catalog_for_prompt(catalog), ensure_ascii=False)}\n\n"
                f"上一版计划（JSON）：\n{json.dumps(normalized, ensure_ascii=False)}\n\n"
                f"校验错误清单：\n" + "\n".join(f"- {e}" for e in errors) +
                "\n\n请按错误清单修正后重新输出完整 DAG JSON。"
            )

    if last_plan is not None and last_errors and degraded_reason != "规划模型输出不是合法 JSON":
        # 模型确实产出了 JSON 但结构/能力不合法：拒收，不假装能跑。
        return {"ok": False, "code": "plan_invalid",
                "error": "计划未通过校验：" + "；".join(last_errors[:4]),
                "errors": last_errors, "plan": last_plan, "history": history,
                "source": "invalid", "degraded": False}
    if last_errors and not degraded_reason:
        degraded_reason = "；".join(last_errors)

    # 规划档不可用 / 无法解析：退回单节点确定性计划并明确标注 degraded。
    fallback = _single_node_plan(goal, catalog)
    normalized, norm_errors = _normalize_plan(fallback, catalog)
    checked = validate_plan(normalized)
    errors = list(norm_errors) + list(checked.get("errors") or [])
    if checked.get("ok"):
        errors += _plan_limits(normalized, checked)
    if not checked.get("ok") or errors:
        return {"ok": False, "code": "plan_invalid",
                "error": "降级单节点计划也未通过校验：" + "；".join(errors[:4]),
                "errors": errors, "plan": normalized, "history": history,
                "source": "invalid", "degraded": False}
    return {"ok": True, "plan": normalized, "verified": checked,
            "source": "fallback_single_node", "degraded": True,
            "reason": degraded_reason or "规划模型不可用，使用单节点降级",
            "errors": [], "history": history}


def merge_results(goal: str, plan: Dict[str, Any],
                  node_results: Dict[str, Dict[str, Any]],
                  merger: Optional[Planner] = None) -> Dict[str, Any]:
    """收口归并：优先调归并模型；失败/降级时输出确定性汇总，不丢节点结果。"""
    goal = str(goal or "").strip()
    # 外部 Agent（DSH/Claude/Codex/部门 Agent）直接给出最终文字时，原样交付，
    # 不再让归并模型二次摘要。
    for node in plan.get("nodes") or []:
        row = node_results.get(str(node.get("id") or "")) or {}
        result = row.get("result")
        if isinstance(result, dict) and str(result.get("final_output") or "").strip():
            return {"output": str(result["final_output"]), "source": "agent",
                    "degraded": False, "reason": ""}
    # 有报告官产出的最终 markdown 时直接交付它：不要再用归并模型把一份完整
    # 报告压缩成摘要，更不能在模型漏读节点结果时误报“未完成”。
    for node in plan.get("nodes") or []:
        if _cap_tail(node.get("capability")) not in ("chain_report", "report"):
            continue
        row = node_results.get(str(node.get("id") or "")) or {}
        result = row.get("result")
        markdown = result.get("markdown") if isinstance(result, dict) else ""
        if str(markdown or "").strip():
            return {"output": str(markdown), "source": "report_node",
                    "degraded": False, "reason": ""}
    pieces: List[Dict[str, Any]] = []
    for node in plan.get("nodes") or []:
        nid = str(node.get("id") or "")
        row = node_results.get(nid) or {}
        pieces.append({
            "id": nid,
            "question": node.get("question") or node.get("produces") or "",
            "produces": node.get("produces") or nid,
            "capability": node.get("capability") or "",
            "action": node.get("action") or "",
            "state": row.get("state") or "unknown",
            "summary": row.get("summary") or "",
            "result": row.get("result"),
            "error": row.get("error") or "",
        })
    merge_fn = merger or _default_merger
    prompt = (
        f"用户目标：{goal}\n\n"
        "以下是各执行节点的状态与结果（JSON）：\n"
        f"{json.dumps(pieces, ensure_ascii=False, default=str)}\n\n"
        "请统一归并成一份面向用户的中文结果：先给结论，再列各节点关键发现与"
        "失败/缺失项；不要编造节点没有返回的数据。"
    )
    system = "你是结果归并器。只基于给定节点结果写最终答复，标注失败和未完成项。"
    degraded_reason = ""
    try:
        res = merge_fn(prompt, system)
        if not isinstance(res, dict):
            res = {"ok": True, "text": str(res)}
        if res.get("ok") and not res.get("degraded") and str(res.get("text") or "").strip():
            return {"output": str(res["text"]).strip(), "source": "llm",
                    "degraded": False, "reason": ""}
        degraded_reason = str(res.get("reason") or "归并模型不可用")
    except Exception as e:  # noqa: BLE001
        degraded_reason = f"{type(e).__name__}: {e}"

    lines = [f"# 编排结果：{goal or '(未命名目标)'}", "",
             "> 归并模型不可用，以下为节点产出的确定性汇总"
             + (f"（{degraded_reason}）" if degraded_reason else "") + "。", ""]
    for piece in pieces:
        lines.append(
            f"## {piece['id']} · {piece['question']} "
            f"[{piece['capability']}/{piece['action']} · {piece['state']}]")
        if piece.get("summary"):
            lines.append("")
            lines.append(str(piece["summary"]))
        elif piece.get("result") is not None:
            lines.append("")
            lines.append(json.dumps(piece["result"], ensure_ascii=False, default=str))
        elif piece.get("error"):
            lines.append("")
            lines.append(f"失败：{piece['error']}")
        lines.append("")
    return {"output": "\n".join(lines).strip(), "source": "fallback",
            "degraded": True, "reason": degraded_reason or "归并模型不可用"}
