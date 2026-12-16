"""消息流转骨架的加载与漂移校验（flow-spec/1.0）。

为什么要有这一层
----------------
`flow.py` 画的是**一次运行的消息序列**，边是从 trace 里“读出来”的；而
`docs/MESSAGE_FLOW.md` 又用文字列了一遍角色与顺序。三处分头维护，改一处忘两处，
就会出现“文档说 A，代码发的是 B”。

这里把骨架收成一份数据（`spec/flow.json`）：角色、边、阶段、循环、硬顺序都在里面；
`check_trace()` 拿真实 trace 与之比对，报三类漂移：

- ``actor_undeclared``：trace 里出现了 spec 没声明的角色；
- ``edge_undeclared``：trace 里出现了 spec 没声明的边（谁→谁）；
- ``edge_unused``：spec 声明了边缘，但这次 run 没走到（不一定错，按需核对）。

用法
----
    python -m multi_agent.observability.flow_spec                      # 只校验 spec 自身
    python -m multi_agent.observability.flow_spec --trace flow_trace.json
    python -m multi_agent.observability.flow_spec --trace flow_trace.json --strict

代码里：

    from multi_agent.observability.flow_spec import load_spec, check_trace
    issues = check_trace(trace)          # trace 只用 .actors / .messages 两个属性，鸭子类型

边界：本模块只管“骨架对不对”，不管画得好看不好看、不管措辞。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def default_spec_path() -> Path:
    """仓库根的 spec/flow.json（不依赖 cwd）。"""
    return Path(__file__).resolve().parents[2] / "spec" / "flow.json"


def load_spec(path: Optional[str | Path] = None) -> Dict[str, Any]:
    p = Path(path) if path else default_spec_path()
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _ids(spec: Dict[str, Any]) -> List[str]:
    return [str(a.get("id")) for a in (spec.get("actors") or [])]


def validate_spec(spec: Dict[str, Any]) -> List[str]:
    """spec 自身的结构校验（不涉及 trace）。"""
    issues: List[str] = []
    actors = spec.get("actors") or []
    ids = _ids(spec)
    if not actors:
        issues.append("spec 未声明任何角色")
    if len(ids) != len(set(ids)):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        issues.append(f"角色 id 重复：{dup}")
    if not spec.get("edges"):
        issues.append("spec 未声明任何边")
    known = set(ids)

    def _resolve(aid: str, dynamic: Sequence[str]) -> bool:
        if aid in known:
            return True
        return any(fnmatch.fnmatch(aid, d) for d in dynamic)

    dynamic = [i for i in ids if "*" in i or "?" in i]
    for e in spec.get("edges") or []:
        for side in ("src", "dst"):
            aid = str(e.get(side) or "")
            if not aid:
                issues.append(f"边缺 {side}：{e}")
            elif not _resolve(aid, dynamic):
                issues.append(f"边引用了未声明角色：{aid}（{e.get('label')}）")
    stages = spec.get("stages") or []
    used_stages = {str(e.get("stage")) for e in (spec.get("edges") or []) if e.get("stage")}
    unknown = sorted(used_stages - set(stages))
    if unknown:
        issues.append(f"边用了未在 stages 里列出的阶段：{unknown}")
    hard = spec.get("hard_order") or []
    bad = [s for s in hard if s not in stages]
    if bad:
        issues.append(f"hard_order 引用了未定义的阶段：{bad}")
    return issues


def _trace_actors(trace: Any) -> List[str]:
    out: List[str] = []
    for a in getattr(trace, "actors", None) or []:
        out.append(str(a[0] if isinstance(a, (list, tuple)) else a))
    return out


def _trace_edges(trace: Any) -> List[Tuple[str, str]]:
    edges: List[Tuple[str, str]] = []
    for m in getattr(trace, "messages", None) or []:
        src, dst = getattr(m, "src", None), getattr(m, "dst", None)
        if src and dst:
            edges.append((str(src), str(dst)))
    return edges


def check_trace(trace: Any, spec: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    """把一次 trace 与骨架比对，返回 {'actor_undeclared': [...], 'edge_undeclared': [...], 'edge_unused': [...]}。"""
    spec = spec or load_spec()
    ids = _ids(spec)
    dynamic = [i for i in ids if "*" in i or "?" in i]

    def _match(aid: str, pattern: str) -> bool:
        return aid == pattern or fnmatch.fnmatch(aid, pattern)

    def _declared_actor(aid: str) -> bool:
        return any(_match(aid, p) for p in ids)

    actor_undeclared = [a for a in _trace_actors(trace) if not _declared_actor(a)]

    declared_edges = [(str(e.get("src")), str(e.get("dst"))) for e in (spec.get("edges") or [])]
    used = _trace_edges(trace)

    def _declared_edge(src: str, dst: str) -> bool:
        for ps, pd in declared_edges:
            if _match(src, ps) and _match(dst, pd):
                return True
        return False

    edge_undeclared = [f"{s}→{d}" for s, d in used if not _declared_edge(s, d)]
    used_set = set(used)

    def _used_edge(ps: str, pd: str) -> bool:
        for s, d in used_set:
            if _match(s, ps) and _match(d, pd):
                return True
        return False

    edge_unused = [f"{s}→{d}" for s, d in declared_edges if not _used_edge(s, d)]
    return {
        "actor_undeclared": sorted(set(actor_undeclared)),
        "edge_undeclared": sorted(set(edge_undeclared)),
        "edge_unused": edge_unused,
    }


def _load_trace(path: str | Path) -> Any:
    """从 flow_trace.json 回放：只要能在 JSON 里找到 actors / messages 两段即可。"""
    from types import SimpleNamespace

    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    actors = raw.get("actors") or []
    msgs = [
        SimpleNamespace(src=m.get("src"), dst=m.get("dst"), label=m.get("label"))
        for m in (raw.get("messages") or [])
    ]
    return SimpleNamespace(actors=actors, messages=msgs)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="校验消息流转骨架 spec/flow.json，可选比对一次 trace")
    ap.add_argument("--spec", default="", help="骨架路径，默认 spec/flow.json")
    ap.add_argument("--trace", default="", help="flow_trace.json，给了就做漂移比对")
    ap.add_argument("--strict", action="store_true", help="edge_unused 也算失败")
    ap.add_argument("--json", action="store_true", help="输出结构化回执")
    args = ap.parse_args(argv)

    spec = load_spec(args.spec or None)
    issues = validate_spec(spec)
    drift: Dict[str, List[str]] = {}
    if args.trace:
        drift = check_trace(_load_trace(args.trace), spec)
    hard_drift = [f"角色未声明：{a}" for a in drift.get("actor_undeclared", [])]
    hard_drift += [f"边未声明：{e}" for e in drift.get("edge_undeclared", [])]
    if args.strict:
        hard_drift += [f"声明边未走到：{e}" for e in drift.get("edge_unused", [])]
    failed = bool(issues or hard_drift)

    if args.json:
        print(json.dumps({"ok": not failed, "spec_issues": issues, "drift": drift,
                          "strict": bool(args.strict)}, ensure_ascii=False, indent=2))
    else:
        print(f"骨架 {spec.get('version', '?')}：角色 {len(spec.get('actors') or [])} 个，"
              f"边 {len(spec.get('edges') or [])} 条，阶段 {' → '.join(spec.get('stages') or [])}")
        for i in issues:
            print(f"  [spec] {i}")
        for k, v in drift.items():
            print(f"  [trace] {k}: {len(v)} 项" + (f" → {v}" if v else ""))
        print("结论：" + ("不通过" if failed else "通过"))
    return 1 if failed else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())