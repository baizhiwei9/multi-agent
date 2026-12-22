"""Server Develop 的 DAG 调用图：Supervisor → 多个开发子 Agent → 汇总 → 评审/测试 → 发布。

图不是事后手画：Supervisor 每轮通过 DSH 原生 `subagent` 工具真正开了哪些子 Agent，
来自 SDK 的 ``subagent.started/finished`` 通知；评审/测试/发布节点来自本流程的真实
轮次结果。节点/边是标准 DAG 结构，页面直接渲染，也会写到 ``call_graph.json`` /
``call_graph.md``，并尽量用现有 ``observability.pipeline_map`` 画一张 PNG。
"""
from __future__ import annotations

import json
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _short(value: Any, limit: int = 240) -> str:
    text = value if isinstance(value, str) else str(value or "")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _state_for_review(review: Dict[str, Any]) -> str:
    verdict = str(review.get("verdict") or "").lower()
    if verdict == "pass":
        return "ok"
    if verdict == "suspect":
        return "warn"
    return "fail"


def _state_for_test(test: Dict[str, Any]) -> str:
    verdict = str(test.get("verdict") or "").lower()
    if verdict == "pass":
        return "ok"
    if verdict == "empty":
        return "warn"
    return "fail"


def _state_for_child(finished: Optional[Dict[str, Any]]) -> str:
    if not finished:
        return "running"
    return "ok" if str(finished.get("status") or "") == "ok" else "fail"


def _node(nodes: List[Dict[str, Any]], node_id: str, label: str, kind: str,
          state: str, round_no: int = 0, *, action: str = "",
          detail: str = "", session_id: str = "", parent: str = "") -> Dict[str, Any]:
    node = {
        "id": node_id, "label": label, "kind": kind, "state": state,
        "round": round_no, "action": action, "detail": _short(detail),
        "session_id": session_id, "parent": parent,
    }
    nodes.append(node)
    return node


def _edge(edges: List[Dict[str, str]], src: str, dst: str, label: str = "") -> None:
    if not src or not dst or src == dst:
        return
    edges.append({"from": src, "to": dst, "label": label})


def _levels(nodes: List[Dict[str, Any]], edges: List[Dict[str, str]]) -> None:
    """拓扑分层（最长路径）；遇到异常环就把剩余节点放同一层，不抛错。"""
    indeg: Dict[str, int] = {n["id"]: 0 for n in nodes}
    children: Dict[str, List[str]] = defaultdict(list)
    for e in edges:
        if e["from"] in indeg and e["to"] in indeg and e["to"] not in children[e["from"]]:
            children[e["from"]].append(e["to"])
            indeg[e["to"]] += 1
    level: Dict[str, int] = {n["id"]: 0 for n in nodes}
    q = deque([n["id"] for n in nodes if indeg[n["id"]] == 0])
    seen = 0
    while q:
        cur = q.popleft()
        seen += 1
        for nxt in children[cur]:
            level[nxt] = max(level[nxt], level[cur] + 1)
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    if seen < len(nodes):
        # 理论上不会发生；真出现环时给未处理节点一个稳定层级，页面仍能画出来。
        for n in nodes:
            if indeg[n["id"]] > 0:
                level[n["id"]] = 0
    for n in nodes:
        n["level"] = level[n["id"]]


def build_call_graph(run: Dict[str, Any]) -> Dict[str, Any]:
    """从一次 Server Develop run 的真实状态构建 DAG。"""
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, str]] = []
    _node(nodes, "input", "用户需求", "input", "ok", 0, action="goal",
          detail=str(run.get("requirement") or ""))
    agents_total = 0
    agents_by_round: Dict[str, int] = {}
    previous_gate = ""
    last_node = "input"

    for idx, rnd in enumerate(run.get("rounds") or []):
        n = int(rnd.get("round") or (idx + 1))
        dev = rnd.get("dev") or {}
        review = rnd.get("review") or {}
        test = rnd.get("test") or {}
        passed = bool(rnd.get("passed"))

        plan_id = f"r{n}:supervisor:plan"
        _node(nodes, plan_id,
              f"Supervisor 拆单 · 第{n}轮", "supervisor",
              "ok" if dev.get("ok") else "fail", n, action="plan",
              detail=str(dev.get("summary") or dev.get("error") or ""))
        if previous_gate:
            _edge(edges, previous_gate, plan_id, "打回修复")
        else:
            _edge(edges, "input", plan_id, "需求")
        last_node = plan_id

        root = str(dev.get("root_session_id") or dev.get("session_id")
                   or run.get("session_id") or "")
        subs = dev.get("subagents") if isinstance(dev.get("subagents"), dict) else {}
        started = [item for item in (subs.get("started") or [])
                   if isinstance(item, dict) and item.get("childSessionId")]
        finished_rows = [item for item in (subs.get("finished") or [])
                         if isinstance(item, dict) and item.get("childSessionId")]
        finished = {}
        for item in finished_rows:
            finished[str(item.get("childSessionId"))] = item
        # 去重，保留第一次 started（顺序就是实际创建顺序）。
        unique: List[Dict[str, Any]] = []
        seen_children = set()
        for item in started:
            child = str(item.get("childSessionId"))
            if child in seen_children:
                continue
            seen_children.add(child)
            unique.append(item)
        started = unique
        child_ids = {str(item.get("childSessionId")) for item in started}
        direct = [item for item in started
                  if str(item.get("parentSessionId")) == root]
        if not direct:
            # 根会话标识没对齐时，把没有子 Agent 祖先的 top-level 当直接子 Agent。
            nonzero = [item for item in started
                       if str(item.get("parentSessionId")) not in child_ids]
            direct = nonzero
        direct_ids = {str(item.get("childSessionId")) for item in direct}

        child_nodes: Dict[str, str] = {}
        for i, item in enumerate(started, start=1):
            child = str(item.get("childSessionId"))
            parent_session = str(item.get("parentSessionId") or "")
            fin = finished.get(child)
            is_direct = child in direct_ids
            label = (f"开发子 Agent {i} · 第{n}轮" if is_direct
                     else f"子 Agent {i} · 第{n}轮")
            node_id = f"r{n}:agent:{child}"
            _node(nodes, node_id, label, "developer" if is_direct else "subagent",
                  _state_for_child(fin), n, action="develop",
                  detail=str((fin or {}).get("summary") or ""),
                  session_id=child, parent=parent_session)
            child_nodes[child] = node_id
        for item in started:
            child = str(item.get("childSessionId"))
            parent_session = str(item.get("parentSessionId") or "")
            parent_node = (plan_id if parent_session == root or parent_session not in child_nodes
                           else child_nodes.get(parent_session, plan_id))
            _edge(edges, parent_node, child_nodes[child],
                  "派发子任务" if parent_session == root else "派发")
        agents_by_round[str(n)] = len(direct_ids)
        agents_total += len(direct_ids)

        if started:
            last_dev_nodes = [child_nodes[str(item.get("childSessionId"))]
                              for item in direct]
        else:
            dev_id = f"r{n}:dev"
            _node(nodes, dev_id,
                  f"开发（{'示例补丁' if dev.get('method') == 'demo' else '未拆分子 Agent'}）· 第{n}轮",
                  "developer", "ok" if dev.get("ok") else "fail", n,
                  action="develop", detail=str(dev.get("summary") or dev.get("error") or ""))
            _edge(edges, plan_id, dev_id, "开发")
            last_dev_nodes = [dev_id]
            last_node = dev_id

        agg_id = f"r{n}:supervisor:aggregate"
        agg_state = "ok" if dev.get("ok") and dev.get("changed_files") else "fail"
        _node(nodes, agg_id, f"Supervisor 汇总 · 第{n}轮", "supervisor", agg_state, n,
              action="aggregate", detail=str(dev.get("summary") or ""))
        for dev_node in last_dev_nodes:
            _edge(edges, dev_node, agg_id, "汇总")
        last_node = agg_id

        if review:
            review_id = f"r{n}:review"
            _node(nodes, review_id, f"代码评审 · 第{n}轮", "review",
                  _state_for_review(review), n, action="review",
                  detail="verdict=%s findings=%s" % (
                      review.get("verdict"),
                      review.get("total_findings", len(review.get("findings") or []))))
            _edge(edges, agg_id, review_id, "评审")
            last_node = review_id
        if test:
            test_id = f"r{n}:test"
            _node(nodes, test_id, f"发布前测试 · 第{n}轮", "test",
                  _state_for_test(test), n, action="release_test",
                  detail="%s passed / %s failed / %s errors" % (
                      test.get("passed", 0), test.get("failed", 0),
                      test.get("errors", 0)))
            if review:
                _edge(edges, last_node, test_id, "测试")
            else:
                _edge(edges, agg_id, test_id, "测试")
            last_node = test_id
        if review and test:
            gate_id = f"r{n}:gate"
            _node(nodes, gate_id, f"门禁 · 第{n}轮", "gate",
                  "ok" if passed else "fail", n, action="gate",
                  detail="通过" if passed else "打回修复")
            _edge(edges, f"r{n}:review", gate_id, "评审结论")
            _edge(edges, f"r{n}:test", gate_id, "测试结论")
            last_node = gate_id
            previous_gate = gate_id
        else:
            previous_gate = ""

    if run.get("ok"):
        publish_id = "publish"
        _node(nodes, publish_id, "发布包（zip）", "publish", "ok", 0,
              action="publish", detail="评审/测试通过后生成的 zip 发布包")
        _edge(edges, last_node, publish_id, "通过")
    elif str(run.get("status") or "") in ("failed", "error") or run.get("error"):
        stop_id = "stop"
        _node(nodes, stop_id, "未通过 / 停止", "stop", "fail", 0,
              action="failed", detail=str(run.get("error") or "流程结束"))
        _edge(edges, last_node, stop_id, "未通过")

    _levels(nodes, edges)
    return {
        "nodes": nodes,
        "edges": edges,
        "developer_agents": agents_total,
        "agents_by_round": agents_by_round,
        "rounds": len(run.get("rounds") or []),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _node_name_map(graph: Dict[str, Any]) -> Dict[str, str]:
    """pipeline_map 用 name 当节点键；把 DAG 的 label 转成唯一 name。"""
    names: Dict[str, str] = {}
    used: Dict[str, int] = {}
    for node in graph.get("nodes") or []:
        base = str(node.get("label") or node.get("id") or "")
        count = used.get(base, 0)
        used[base] = count + 1
        names[str(node["id"])] = base if count == 0 else f"{base} ({count + 1})"
    return names


def _render_pipeline_map(run: Dict[str, Any], graph: Dict[str, Any],
                         out_dir: Path) -> Dict[str, Any]:
    """复用现有 pipeline_map 的“调用框架图”画法；失败只返回 warning。"""
    try:
        from ..observability import pipeline_map
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"import pipeline_map: {exc}"}
    names = _node_name_map(graph)
    parents: Dict[str, List[str]] = defaultdict(list)
    for edge in graph.get("edges") or []:
        if edge.get("from") in names and edge.get("to") in names:
            parents[edge["to"]].append(names[edge["from"]])
    state_map = {"ok": "succeeded", "fail": "failed", "warn": "degraded",
                 "running": "running", "unknown": "pending"}
    steps = []
    for node in graph.get("nodes") or []:
        steps.append({
            "name": names[node["id"]],
            "capability": str(node.get("kind") or ""),
            "action": str(node.get("action") or ""),
            "state": state_map.get(str(node.get("state")), "pending"),
            "depends_on": parents.get(node["id"], []),
        })
    path = out_dir / "pipeline_map.png"
    res = pipeline_map.render_run({
        "run_id": str(run.get("id") or run.get("session_id") or ""),
        "pipeline": "server_develop",
        "steps": steps,
    }, str(path), title="Server Develop · 调用框架图")
    if res.get("ok"):
        res["path"] = str(path)
    return res


def write_call_graph(run: Dict[str, Any], out_dir: str) -> Dict[str, Any]:
    """写出 call_graph.json / .md 与可选的 pipeline_map.png。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    graph = build_call_graph(run)
    json_path = out / "call_graph.json"
    json_path.write_text(json.dumps(graph, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    md_path = out / "call_graph.md"
    lines = [
        "# Server Develop 调用图", "",
        f"- 轮次：{graph['rounds']}",
        f"- 开发子 Agent：{graph['developer_agents']} 个",
        f"- 节点/边：{len(graph['nodes'])} / {len(graph['edges'])}", "",
        "```mermaid",
        "flowchart TD",
    ]
    idmap = {str(node["id"]): f"n{i}" for i, node in enumerate(graph["nodes"])}
    for node in graph["nodes"]:
        label = str(node["label"]).replace('"', "'")
        lines.append(f'    {idmap[str(node["id"])]}["{label}"]')
    for edge in graph["edges"]:
        label = str(edge.get("label") or "").replace('"', "'")
        src = idmap.get(str(edge["from"]), "")
        dst = idmap.get(str(edge["to"]), "")
        if not src or not dst:
            continue
        if label:
            lines.append(f'    {src} -->|{label}| {dst}')
        else:
            lines.append(f'    {src} --> {dst}')
    lines.append("```")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    map_res = _render_pipeline_map(run, graph, out)
    return {"graph": graph, "json": str(json_path), "md": str(md_path),
            "pipeline_map": map_res.get("path") if map_res.get("ok") else "",
            "pipeline_map_json": str(out / "pipeline_map.json")
            if (out / "pipeline_map.json").is_file() else "",
            "pipeline_map_ok": bool(map_res.get("ok")),
            "warnings": [map_res.get("reason")] if not map_res.get("ok") else []}


__all__ = ["build_call_graph", "write_call_graph"]
