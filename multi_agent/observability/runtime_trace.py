"""通用运行追踪：调用关系、模型调用、费用，程序退出时自动出图。

为什么放在框架而不是某个应用
----------------------------
- 角色/调用/模型调用/费用是**跨应用**的：ResearchLab、ChainScope、BalanceAI 都需要；
- 应用只应提供：角色名、pipeline、业务报告；通用采集/记账/渲染放这里；
- 财务应用里的“金额图”是业务金额，和模型 token 费用不是一回事，不能混；
- 一个进程注册 `atexit`，退出时统一落盘，不依赖模型“记得”写报告。

用法
----
    from multi_agent.observability.runtime_trace import start
    start("/path/to/out", title="ChainScope", include_prefixes=("ChainScope", "multi_agent"))

框架 LLM 层会自动记录 `llm.chat` 的 usage；AgentRuntime 会记录每次
`capability/action` 调用；应用若用自己的 HTTP 适配层，可显式调用
`record_model_call(...)`。退出时产出：
- runtime_trace.json / runtime_calls.json / runtime_model_calls.json
- runtime_report.md
- runtime_call_graph.png / runtime_cost.png（有 matplotlib 时）
"""
from __future__ import annotations

import atexit
import json
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .cost import UsageLedger

_ACTIVE: List["RuntimeTrace"] = []
_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class RuntimeTrace:
    """一次进程的观测记录；start() 注册 atexit，finish() 落盘。"""

    def __init__(self, out_dir: str | Path, *, title: str = "运行追踪",
                 include_prefixes: Sequence[str] = (), profile: bool = True,
                 atexit_enabled: bool = True, app: str = "") -> None:
        self.out_dir = Path(out_dir)
        self.title = title
        self.app = app or title
        self.include_prefixes = tuple(include_prefixes or ("multi_agent",))
        self.profile = bool(profile)
        self.atexit_enabled = bool(atexit_enabled)
        self.calls: List[Dict[str, Any]] = []
        self.agent_calls: List[Dict[str, Any]] = []
        self.model_calls: List[Dict[str, Any]] = []
        self.ledger = UsageLedger()
        self._stack: List[int] = []
        self._active_frames: Dict[int, int] = {}
        self._started = False
        self._finished = False
        self._previous_profile = None
        self._lock = threading.RLock()

    # ---------------- lifecycle
    def start(self) -> "RuntimeTrace":
        if self._started:
            return self
        self._started = True
        self.out_dir.mkdir(parents=True, exist_ok=True)
        try:
            from ..integrations import llm as llm_layer
            llm_layer.add_usage_sink(self.record_model_call)
        except Exception:  # noqa: BLE001 - 观测失败不影响主流程
            pass
        with _LOCK:
            _ACTIVE.append(self)
        if self.atexit_enabled:
            atexit.register(self.finish)
        if self.profile:
            self._previous_profile = sys.getprofile()

            def _chain(frame, event, arg):
                self._profile(frame, event, arg)
                prev = self._previous_profile
                if prev is not None:
                    prev(frame, event, arg)

            self._chain = _chain
            sys.setprofile(_chain)
        return self

    def finish(self) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
        try:
            if self.profile and sys.getprofile() is getattr(self, "_chain", None):
                sys.setprofile(self._previous_profile)
        except Exception:  # noqa: BLE001
            pass
        try:
            from ..integrations import llm as llm_layer
            llm_layer.remove_usage_sink(self.record_model_call)
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.atexit_enabled:
                atexit.unregister(self.finish)
        except Exception:  # noqa: BLE001
            pass
        with _LOCK:
            if self in _ACTIVE:
                _ACTIVE.remove(self)
        try:
            self._write()
        except Exception as exc:  # noqa: BLE001 - 退出时不能抛异常
            try:
                self.out_dir.mkdir(parents=True, exist_ok=True)
                (self.out_dir / "runtime_trace_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass

    # ---------------- capture
    def _profile(self, frame, event: str, arg: Any) -> None:
        mod = str(frame.f_globals.get("__name__") or "")
        if not mod.startswith(self.include_prefixes):
            return
        if mod == __name__:
            return
        if event == "call":
            parent = self._stack[-1] if self._stack else None
            rec = {
                "id": len(self.calls), "parent": parent, "module": mod,
                "function": frame.f_code.co_name,
                "qualname": getattr(frame.f_code, "co_qualname", frame.f_code.co_name),
                "start": time.perf_counter(), "elapsed_s": None,
            }
            self.calls.append(rec)
            self._stack.append(rec["id"])
            self._active_frames[id(frame)] = rec["id"]
        elif event == "return":
            cid = self._active_frames.pop(id(frame), None)
            if cid is not None:
                rec = self.calls[cid]
                rec["elapsed_s"] = round(time.perf_counter() - rec["start"], 6)
                if self._stack and self._stack[-1] == cid:
                    self._stack.pop()

    def record_agent_call(self, *, agent_id: str = "", capability: str = "",
                          action: str = "", duration_ms: int = 0,
                          ok: bool = True, error: str = "") -> None:
        with self._lock:
            self.agent_calls.append({
                "ts": _now(), "agent_id": agent_id, "capability": capability,
                "action": action, "duration_ms": int(duration_ms or 0),
                "ok": bool(ok), "error": str(error or ""),
            })

    def record_model_call(self, event: Dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        ev = dict(event)
        ev.setdefault("ts", _now())
        with self._lock:
            self.model_calls.append(ev)
            usage = ev.get("usage")
            model = str(ev.get("model") or (usage or {}).get("model") or "")
            if isinstance(usage, dict):
                self.ledger.add(str(ev.get("caller") or ev.get("profile") or ""),
                                usage, model=model)

    # ---------------- outputs
    def _aggregate(self) -> Dict[str, Any]:
        by: Dict[str, Dict[str, Any]] = {}
        edges: Counter = Counter()
        for c in self.calls:
            key = f"{c['module']}.{c['qualname']}"
            row = by.setdefault(key, {"key": key, "module": c["module"],
                                      "function": c["function"], "calls": 0,
                                      "elapsed_s": 0.0})
            row["calls"] += 1
            row["elapsed_s"] += float(c.get("elapsed_s") or 0)
            if c.get("parent") is not None:
                p = self.calls[c["parent"]]
                edges[f"{p['module']}.{p['qualname']} -> {key}"] += 1
        rows = sorted(by.values(), key=lambda r: (r["calls"], r["elapsed_s"]), reverse=True)
        return {"functions": rows, "edges": [{"edge": k, "count": v}
                                             for k, v in edges.most_common(80)]}

    def _write(self) -> None:
        agg = self._aggregate()
        cost = self.ledger.summary() if self.model_calls else {}
        payload = {
            "title": self.title, "app": self.app, "generated_at": _now(),
            "out_dir": str(self.out_dir), "model_calls": self.model_calls,
            "agent_calls": self.agent_calls, "cost": cost,
            "functions": agg["functions"], "edges": agg["edges"],
            "calls_count": len(self.calls),
        }
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "runtime_trace.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        (self.out_dir / "runtime_calls.json").write_text(
            json.dumps(self.calls, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        (self.out_dir / "runtime_model_calls.json").write_text(
            json.dumps(self.model_calls, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        (self.out_dir / "runtime_cost.json").write_text(
            json.dumps(cost, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        self._write_report(payload, agg, cost)
        self._render(agg, cost)

    def _write_report(self, payload: Dict[str, Any], agg: Dict[str, Any],
                      cost: Dict[str, Any]) -> None:
        md = [f"# {self.title} · 运行追踪报告", "",
              f"- 生成：{_now()}（程序退出时由代码生成，不调用模型）",
              f"- 应用：{self.app}",
              f"- 函数调用记录：{len(self.calls)}；Agent 动作：{len(self.agent_calls)}；模型调用：{len(self.model_calls)}",
              "", "## 模型调用与费用", ""]
        if self.model_calls:
            md += ["| # | 时间 | caller/profile | model | prompt | completion | 耗时 | ok |",
                   "|---|---|---|---|---|---|---|---|"]
            for i, e in enumerate(self.model_calls, 1):
                u = e.get("usage") or {}
                md.append(f"| {i} | {e.get('ts','')} | {e.get('caller') or e.get('profile') or ''} | "
                          f"{e.get('model','')} | {u.get('prompt_tokens',0)} | "
                          f"{u.get('completion_tokens',0)} | {e.get('elapsed_s','')}s | {e.get('ok','')} |")
            md += [""]
        else:
            md += ["- 没有捕获到模型调用（应用可能绕过框架 LLM 层，且未显式 record_model_call）。", ""]
        if cost and cost.get("rows"):
            md += ["| 模型 | 调用方 | 输入 | 缓存 | 输出 | 费用 |",
                   "|---|---|---|---|---|---|"]
            for r in cost.get("rows") or []:
                md.append(f"| {r.get('model')} | {'、'.join(r.get('callers') or [])} | "
                          f"{r.get('prompt')} | {r.get('cached')} | {r.get('completion')} | "
                          f"{r.get('cost',0):.6f} {cost.get('currency','CNY')} |")
            md += ["", f"- 合计：{cost.get('total',0):.6f} {cost.get('currency','CNY')}；"
                   f"未定价：{'、'.join(cost.get('missing') or []) or '无'}"]
        else:
            md += ["- 没有费用记录（无 usage 或模型未定价）。"]
        md += ["", "## Agent 动作", ""]
        if self.agent_calls:
            md += ["| 时间 | agent | capability/action | 耗时(ms) | ok |",
                   "|---|---|---|---|---|"]
            for e in self.agent_calls:
                md.append(f"| {e.get('ts')} | {e.get('agent_id')} | "
                          f"{e.get('capability')}/{e.get('action')} | {e.get('duration_ms')} | {e.get('ok')} |")
        else:
            md += ["- 没有 AgentRuntime 动作记录（local 调用或未启用 hook）。"]
        md += ["", "## 调用最多的函数", "", "| 函数 | 次数 | 累计耗时 |", "|---|---|---|"]
        for r in agg.get("functions", [])[:30]:
            md.append(f"| {r['key']} | {r['calls']} | {r['elapsed_s']:.4f}s |")
        (self.out_dir / "runtime_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    def _render(self, agg: Dict[str, Any], cost: Dict[str, Any]) -> None:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            try:
                from .flow import _font_path
                from matplotlib import font_manager
                fp = _font_path()
                font_manager.fontManager.addfont(str(fp))
                matplotlib.rcParams["font.family"] = font_manager.FontProperties(fname=str(fp)).get_name()
                matplotlib.rcParams["axes.unicode_minus"] = False
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            return
        try:
            self._render_cost(cost, plt)
            self._render_call_graph(agg, plt)
        except Exception:  # noqa: BLE001 - 图失败不影响报告
            pass

    def _render_cost(self, cost: Dict[str, Any], plt: Any) -> None:
        rows = (cost or {}).get("rows") or []
        if not rows:
            return
        labels = [f"{r.get('model','')}\\n{'/'.join(r.get('callers') or [])}" for r in rows[:10]]
        vals = [float(r.get("cost") or 0) for r in rows[:10]]
        fig, ax = plt.subplots(figsize=(10, max(3, 0.5 * len(labels) + 1.5)))
        ax.barh(range(len(labels)), vals, color="#7c3aed")
        ax.set_yticks(range(len(labels)))
        ax.set_yticklabels(labels, fontsize=8)
        ax.invert_yaxis()
        ax.set_xlabel(f"cost ({cost.get('currency','CNY')})")
        ax.set_title("Model cost by model/caller")
        fig.tight_layout()
        fig.savefig(self.out_dir / "runtime_cost.png", dpi=140)
        plt.close(fig)

    def _render_call_graph(self, agg: Dict[str, Any], plt: Any) -> None:
        # 用“边”来选节点：只取两端都不是生成器/lambda 的边，图才有可读的调用关系。
        edges = []
        for e in agg.get("edges", []):
            p, _, c = e["edge"].partition(" -> ")
            if "<" in p or "<" in c:
                continue
            edges.append((p, c, e["count"]))
        if not edges:
            return
        keys_set = set()
        for p, c, _ in edges[:15]:
            keys_set.add(p); keys_set.add(c)
        keys = list(keys_set)
        idx = {k: i for i, k in enumerate(keys)}
        names = [k.rsplit(".", 1)[-1] for k in keys]
        idx = {k: i for i, k in enumerate(keys)}
        import math
        fig, ax = plt.subplots(figsize=(10, 8))
        n = len(keys)
        pts = {}
        for i, k in enumerate(keys):
            a = 2 * math.pi * i / max(1, n)
            pts[k] = (math.cos(a), math.sin(a))
            ax.add_patch(plt.Circle(pts[k], 0.07, color="#eef2ff", ec="#4f46e5", zorder=2))
            ax.text(pts[k][0], pts[k][1] - 0.14, names[i][:24], ha="center", va="top", fontsize=7)
        for p, c, count in edges[:15]:
            x1, y1 = pts[p]; x2, y2 = pts[c]
            ax.annotate("", xy=(x2, y2), xytext=(x1, y1),
                        arrowprops=dict(arrowstyle="->", color="#94a3b8", lw=0.8,
                                        shrinkA=9, shrinkB=9, connectionstyle="arc3,rad=0.12"))
        ax.set_xlim(-1.4, 1.4); ax.set_ylim(-1.4, 1.4); ax.axis("off")
        ax.set_title("Call graph (top edges; labels = function names)")
        fig.tight_layout()
        fig.savefig(self.out_dir / "runtime_call_graph.png", dpi=140)
        plt.close(fig)


# ---------------- module-level convenience
def start(out_dir: str | Path, **kwargs: Any) -> RuntimeTrace:
    return RuntimeTrace(out_dir, **kwargs).start()


def active() -> Optional[RuntimeTrace]:
    with _LOCK:
        return _ACTIVE[-1] if _ACTIVE else None


def record_agent_call(**kwargs: Any) -> None:
    with _LOCK:
        traces = list(_ACTIVE)
    for t in traces:
        try:
            t.record_agent_call(**kwargs)
        except Exception:  # noqa: BLE001
            pass


def record_model_call(event: Dict[str, Any]) -> None:
    with _LOCK:
        traces = list(_ACTIVE)
    for t in traces:
        try:
            t.record_model_call(event)
        except Exception:  # noqa: BLE001
            pass


def finish_all() -> None:
    with _LOCK:
        traces = list(_ACTIVE)
    for t in traces:
        t.finish()
