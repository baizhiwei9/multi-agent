"""Coordinator：按 DAG 推进任务，结果落 DBManager。

它既是"协调者 Agent"（注册 capability=coordinator，接受 start/status/notify），
也可以在进程内直接 `Coordinator.start()` 使用。

流程（大宗平衡表）
------------------
A 建表 → db.write 平衡表 → B 新闻 → db.append 新闻流
      → Q 修正判定（仅当新闻事件 > 0）→ db.write 判定
      → E 报告 → **审计官 auditor 审报告** → J 终审汇总

**审计级别由协调者控制**（这是设计要点："能不能联网烧 token"不该由 Auditor 自己决定）：

    coord.start("balance_sheet", {"commodity": "copper",
                                 "audit_level": "rule"})   # 默认：纯规则，0 token
    coord.start("balance_sheet", {"commodity": "copper",
                                 "audit_level": "stat"})   # + 统计检验
    coord.start("balance_sheet", {"commodity": "copper",
                                 "audit_level": "llm"})    # + 语义审计（烧 token）

未传时取环境变量 `AUDIT_LEVEL`，再缺省为 `rule` —— **默认永远不联网**。

终态
----
`succeeded` / `failed` / `canceled` / **`degraded`**（跑完了但审计不通，结果需要人看）
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from .client import HubClient
from .dbmanager import DBClient
from .frameworks import asof as _asof
from .frameworks import closure
from .guard import GUARD, normalize as _guard_normalize
from .pipelines import PIPELINES

TERMINAL = ("succeeded", "failed", "canceled", "degraded")
TERMINAL_TASK = ("succeeded", "failed", "canceled")   # 任务终态（扇出等待用）
DEFAULT_AUDIT_LEVEL = "rule"          # ★ 默认最省：纯规则审计，0 网络 0 token


#: LLM 层的动作名（`integrations/llm.py` 的 `LLM_ACTIONS`）。
#: 工具调用并行是 llm 层的参数，只有落到这些步骤上才有意义。
LLM_STEP_ACTIONS = ("chat",)


def _is_llm_step(step: Optional[Dict[str, Any]]) -> bool:
    """这一步是不是 LLM 步骤（只有 LLM 步骤认 `parallel_tools` 这类参数）。"""
    if not isinstance(step, dict):
        return False
    if str(step.get("capability") or "") == "llm":
        return True
    return str(step.get("action") or "") in LLM_STEP_ACTIONS


def _audit_level(params: Optional[Dict[str, Any]]) -> str:
    """审计级别：运行参数 > 环境变量 AUDIT_LEVEL > rule。"""
    if params:
        lv = params.get("audit_level")
        if lv:
            return str(lv)
    return os.environ.get("AUDIT_LEVEL") or DEFAULT_AUDIT_LEVEL


class Coordinator:
    def __init__(self, hub_url: str, token: Optional[str] = None,
                 db: Optional[DBClient] = None):
        self.client = HubClient(hub_url, token=token)
        self.db = db
        self._runs: Dict[str, Dict[str, Any]] = {}
        self._by_name: Dict[str, Dict[str, Dict[str, Any]]] = {}   # reflow 要回流图
        self._suffix: Dict[str, str] = {}                          # 幂等后缀
        self._lock = threading.RLock()
        self._persist_lock = threading.RLock()
        self._persist_status: Dict[str, Any] = {
            "ok": True, "pending": False, "error": "", "failures": 0,
            "last_attempt": 0.0, "last_success": 0.0, "unsaved": [],
        }
        self._flush_thread: Optional[threading.Thread] = None
        self._flush_wake = threading.Event()
        # 防偷懒判定入口：纯代码，读 step["guard"]，不调模型
        self._guard = GUARD

    # ---------- 对外 ----------
    def start(self, pipeline: Any, params: Optional[Dict[str, Any]] = None,
              run_id: Optional[str] = None, *, _ephemeral: bool = False) -> Dict[str, Any]:
        spec = PIPELINES.get(pipeline) if isinstance(pipeline, str) else pipeline
        if not spec:
            raise ValueError(f"未知流水线：{pipeline}")
        run_id = run_id or "r_" + uuid.uuid4().hex[:12]
        # ★ 审计级别在这里定下来，传给 auditor 步骤（默认 rule = 不联网不烧 token）
        params = dict(params or {})
        params["audit_level"] = _audit_level(params)
        # as_of 在**建 run 时**就定下来：格式错不能留到运行期（那时已经跑了一半）；
        # 流水线声明 `"as_of": "required"` 时缺了直接拒绝；晚于今天按今天钳制并留痕。
        _as_of, _asof_findings = _asof.bind(
            params, require=(spec.get("as_of") == "required"))
        if _as_of:
            params["as_of"] = _as_of
        now = time.time()
        run = {"run_id": run_id, "pipeline": spec["name"], "params": params,
               "state": "running", "steps": {}, "channels": {},
               "created": now, "updated": now, "as_of": _as_of,
               # 开关的生效值进快照：事后查“这次为什么没收口”，不必去猜当时开了什么。
               "switches": {"wrap_up": dict(spec.get("wrap_up") or {}),
                            "plan_graph": dict(spec.get("plan_graph") or {})},
               "warnings": [{"step": "as_of", "reason": w} for w in _asof_findings],
               "audit": {"level": params["audit_level"], "verdict": None}}
        if _ephemeral:
            # 动态图不登记进全局 PIPELINES（否则每次 run_graph 都永久长一项）；
            # spec 随 run 快照落库，resume/retry 从快照取，进程重启也能续跑。
            run["pipeline_spec"] = copy.deepcopy(spec)
        # foreach 配错要在建 run 之前就拒绝（否则要等执行线程才发现，run 会卡在 running）
        for step in spec["steps"]:
            fo = step.get("foreach")
            if fo is not None:
                if not isinstance(fo, dict) or not fo.get("from"):
                    raise ValueError(f"步骤 {step.get('name')} 的 foreach 必须是 "
                                     '{"from": "..."} 且 from 非空')
                if fo.get("max") is not None and (isinstance(fo["max"], bool)
                                                   or not isinstance(fo["max"], int)):
                    raise ValueError(f"步骤 {step.get('name')} 的 foreach.max 必须是整数")
        # guard 配错同样要在建 run 之前拒绝：guard 是"判不过就不许过"的闸门，
        # 写错了等于没有闸门，不能留到运行期才发现。
        for step in spec["steps"]:
            if step.get("guard") is not None:
                self._guard_spec_of(step)
        for step in spec["steps"]:
            run["steps"][step["name"]] = {"state": "pending"}
        with self._lock:
            self._runs[run_id] = run
        try:
            # 建 run 的首次落盘是硬要求：失败就明确报错，不能假装已启动
            self._persist(run, strict=True)
        except Exception:
            with self._lock:
                self._runs.pop(run_id, None)
            raise
        threading.Thread(target=self._execute, args=(run_id, copy.deepcopy(spec)),
                         name=f"run-{run_id}", daemon=True).start()
        return self._snapshot(run_id)

    # ---------- 计划图执行（plan_graph）：验图 → 硬闸 → 转 pipeline → 复用 _execute ----------
    def run_graph(self, plan: Dict[str, Any], params: Optional[Dict[str, Any]] = None,
                  *, capability: Optional[str] = None, action: Optional[str] = None,
                  switch: Optional[Dict[str, Any]] = None,
                  max_depth: int = 4, max_width: int = 4,
                  run_id: Optional[str] = None) -> Dict[str, Any]:
        """把模型画的图交给 coordinator 跑——**复用静态流水线同一套执行器**。

        为什么是复用而不是另写执行器：图转成 steps 之后，波次调度、inflight 上限、
        死锁检测、guard/reflow、foreach、断点续跑都已经在 `_execute` 里了；再写一套
        等于两套语义，迟早不一致。

        四道闸按顺序，任一条不过就停在该关并说明原因：
          0. **开关**（`switch`，来自 `Project.plan_graph_config()`）：传了且 `enabled` 为
             false 直接拒（`stage=switch`）——默认关就是不跑，不能靠“没人传所以跑了”；
             enabled 时用它声明的 `max_depth`/`max_width` 覆盖入参；
          1. **验图**（`plan_graph.validate`）：结构/验收可判定/可证伪/可复现；
          2. **硬闸**：深度（波数）> `max_depth`、宽度（单波最大步骤数）> `max_width`
             直接拒——模型画宽图会把 inflight 打满，这是"打开但失控"的入口；
          3. **执行器**：节点没写 `capability`/`action` 时用入参补，两者都缺就拒（不猜）；
          4. **并发**：`concurrency` 取 `min(宽度, max_width)`，不许画多宽就跑多宽。

        返回 `{ok, run_id, snapshot, gate}`；`ok=False` 时 `stage` 是 switch/validate/gate/executor。
        """
        from . import plan_graph as PG

        if switch is not None:                 # 开关：默认关，只有显式开才跑
            if not switch.get("enabled"):
                return {"ok": False, "stage": "switch",
                        "errors": ["plan_graph 开关未开（enabled=false），不执行动态图"]}
            max_depth = int(switch.get("max_depth") or max_depth)
            max_width = int(switch.get("max_width") or max_width)
        res = PG.validate(plan if isinstance(plan, dict) else {})
        if not res.get("ok"):
            return {"ok": False, "stage": "validate", "errors": res.get("errors") or [],
                    "waves": res.get("waves"), "width": res.get("parallel_width")}

        depth = len(res["waves"])
        width = int(res.get("parallel_width") or 0)
        if depth > max_depth:
            return {"ok": False, "stage": "gate",
                    "errors": [f"图深度 {depth} 超过上限 {max_depth}"],
                    "waves": res["waves"], "width": width}
        if width > max_width:
            return {"ok": False, "stage": "gate",
                    "errors": [f"图宽度 {width} 超过上限 {max_width}"],
                    "waves": res["waves"], "width": width}

        conv = PG.to_pipeline(plan, verified=res)
        if not conv.get("ok"):
            return {"ok": False, "stage": "validate", "errors": conv.get("errors") or []}

        nodes = {n.get("id"): n for n in (plan.get("nodes") or []) if isinstance(n, dict)}
        steps: List[Dict[str, Any]] = []
        missing: List[str] = []
        for s in conv["steps"]:
            node = nodes.get(s["name"]) or {}
            cap = node.get("capability") or capability
            act = node.get("action") or action
            if not cap or not act:
                missing.append(str(s["name"]))
                continue
            steps.append({
                "name": s["name"],
                "capability": cap,
                "action": act,
                "depends_on": list(s.get("depends_on") or []),
                "params": {"question": s.get("question"), "produces": s.get("produces"),
                           "accept": s.get("accept"), "refute": s.get("refute")},
            })
        if missing:
            return {"ok": False, "stage": "executor",
                    "errors": [f"节点缺可执行声明（capability/action）：{missing}，"
                               f"请传 capability=/action= 或在节点里写"],
                    "waves": res["waves"], "width": width}

        # 图是一次性的：不写进全局 `PIPELINES`（否则每次调用都永久多一条）。
        # spec 由 start 随 run 快照保存，`resume`/`retry` 从快照取，重试不报“流水线已不存在”。
        name = (f"plan_graph:{(plan.get('goal') or 'untitled')[:32]}:"
                f"{uuid.uuid4().hex[:6]}")
        spec = {
            "name": name,
            "steps": steps,
            "concurrency": max(1, min(width or 1, max_width)),
            "plan_graph": {"enabled": True, "max_depth": max_depth, "max_width": max_width},
        }
        snapshot = self.start(spec, params, run_id=run_id, _ephemeral=True)
        return {"ok": True, "run_id": snapshot["run_id"], "snapshot": snapshot,
                "gate": {"depth": depth, "width": width,
                         "max_depth": max_depth, "max_width": max_width,
                         "concurrency": spec["concurrency"]}}

    def retry(self, run_id: str) -> Dict[str, Any]:
        """失败后**只重跑失败步骤及其下游**（断点续跑）。

        复用 `resume`：已成功的步骤不重做，被上游失败/死锁连坐跳过的步骤会重排——
        这正好就是"失败+下游"的范围，不必再算一遍依赖闭包。
        """
        return self.resume(run_id)

    def status(self, run_id: str) -> Dict[str, Any]:
        with self._lock:
            if run_id in self._runs:
                out = copy.deepcopy(self._runs[run_id])
                out["persistence"] = self.persistence_status()
                return out
        if self.db:
            rec = self.db.read("pipeline_runs", run_id)
            if rec.get("found"):
                out = rec["value"]
                out["persistence"] = self.persistence_status()
                return out
        raise KeyError(run_id)

    def list_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            runs = sorted(self._runs.values(), key=lambda r: r["created"], reverse=True)
        return copy.deepcopy(runs[:limit])

    def import_run(self, run: Dict[str, Any]) -> Dict[str, Any]:
        """导入外部编排器（如 DSH Creative Workbench）已经完成的运行。

        运行由外部真实执行，这里只登记调用图/步骤/用量，供 Hub 的流水线视图可见；
        不重新调度任何 Hub Agent。步骤是 ``{name: {...}}``，``depends_on`` 保留真实调用边。
        """
        if not isinstance(run, dict):
            raise ValueError("import_run 需要运行快照对象")
        snapshot = copy.deepcopy(run)
        run_id = str(snapshot.get("run_id") or ("r_" + uuid.uuid4().hex[:12]))
        snapshot["run_id"] = run_id
        snapshot.setdefault("pipeline", "creative_workbench")
        snapshot.setdefault("state", "succeeded")
        snapshot.setdefault("params", {})
        snapshot.setdefault("channels", {})
        snapshot.setdefault("warnings", [])
        snapshot.setdefault("audit", {"level": "none", "verdict": None})
        steps = snapshot.get("steps") or {}
        if isinstance(steps, list):
            steps = {str(step.get("name") or f"step-{i}"): step for i, step in enumerate(steps) if isinstance(step, dict)}
        if not isinstance(steps, dict):
            raise ValueError("运行快照的 steps 必须是对象或数组")
        snapshot["steps"] = steps
        now = time.time()
        snapshot.setdefault("created", now)
        snapshot.setdefault("updated", now)
        with self._lock:
            self._runs[run_id] = snapshot
        self._persist(snapshot)

        out_dir = (snapshot.get("params") or {}).get("out_dir")
        if out_dir:
            try:
                from .observability.pipeline_map import refresh_manifest, render_run

                context_steps = []
                for name, step in steps.items():
                    item = step if isinstance(step, dict) else {}
                    context_steps.append({
                        "name": name,
                        "capability": item.get("capability"),
                        "action": item.get("action"),
                        "depends_on": list(item.get("depends_on") or []),
                        "state": item.get("state") or "pending",
                        "error": item.get("error"),
                        "reason": item.get("reason"),
                        "degraded": bool(item.get("degraded")),
                    })
                render_run({
                    "run_id": run_id,
                    "pipeline": snapshot.get("pipeline"),
                    "state": snapshot.get("state"),
                    "params": snapshot.get("params") or {},
                    "steps": context_steps,
                    "warnings": snapshot.get("warnings") or [],
                }, os.path.join(str(out_dir), "pipeline_map.png"),
                    title=f"调用框架图 · {snapshot.get('pipeline') or ''}")
                refresh_manifest(str(out_dir))
            except Exception as exc:  # noqa: BLE001 - 画图失败不能回滚登记
                snapshot.setdefault("warnings", []).append(
                    {"step": "pipeline_map", "reason": f"{type(exc).__name__}: {exc}"})
                with self._lock:
                    self._runs[run_id] = snapshot
                self._persist(snapshot)
        return self._snapshot(run_id)

    def wait(self, run_id: str, timeout: float = 300) -> Dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.status(run_id)
            if snap["state"] in TERMINAL:
                return snap
            time.sleep(0.2)
        return self.status(run_id)

    # ---------- 执行 ----------
    def _execute(self, run_id: str, spec: Dict[str, Any],
                 resume: bool = False) -> None:
        steps: List[Dict[str, Any]] = spec["steps"]
        by_name = {s["name"]: s for s in steps}
        with self._lock:
            run = self._runs[run_id]
            # 每次 resume 递增：重跑步骤的幂等键要带后缀，否则命中的是上一次的旧任务
            # （create 命中幂等键直接返回旧回执），等于"没重跑"。
            attempt = int(run.get("resume_count") or 0)
            ctx = {"params": dict(run["params"]),
                   # 顶层 as_of：参数模板里可以直接写 `${as_of}`
                   "as_of": (run["params"] or {}).get("as_of"),
                   "steps": {n: {"state": s.get("state"), "result": s.get("result")}
                             for n, s in run["steps"].items()
                             if s.get("state") in ("succeeded", "skipped")},
                   "refs": {n: dict(s.get("artifact") or {"ref": f"{run_id}:{n}"})
                            for n, s in run["steps"].items()
                            if s.get("state") == "succeeded"},
                   "channels": dict(run.get("channels") or {})}
        # 首次运行仍用旧键 `run_id:step`；resume 后换 `run_id:step:r{n}`
        suffix = "" if attempt <= 0 else f":r{attempt}"
        self._by_name[run_id] = by_name
        self._suffix[run_id] = suffix
        pending = [s["name"] for s in steps]
        if resume:
            # 断点续跑：只在"真的完成过"的步骤上停手。
            # · succeeded → 不重做；
            # · when 条件跳过的 → 不重做（本来就该跳过）；
            # · 被上游失败/死锁连坐跳过的 → 必须重排，否则续跑后这条链一步没跑，
            #   run 却标 succeeded（风险/审计闸门整条被绕过去）。
            pending = [n for n in pending
                       if self._should_rerun(run["steps"].get(n) or {})]
            for n in pending:
                self._set_step(run_id, n, {"state": "pending", "resumed": True,
                                           "error": None, "result": None})
        failed = False

        while pending:
            progressed = False
            batch: List[tuple] = []      # 本波可并行的 (name, step, params)
            for name in list(pending):
                step = by_name[name]
                deps = step.get("depends_on") or []
                dep_states = [self._step_state(run_id, d) for d in deps]
                if any(s == "failed" for s in dep_states):
                    self._skip_step(run_id, name, "upstream_failed", "上游失败")
                    pending.remove(name)
                    progressed = True
                    continue
                skipped_deps = [d for d, s in zip(deps, dep_states) if s == "skipped"]
                if skipped_deps and not self._allows_skipped(step, skipped_deps):
                    self._skip_step(run_id, name, "upstream_skipped",
                                    f"上游被跳过：{', '.join(skipped_deps)}")
                    pending.remove(name)
                    progressed = True
                    continue
                if not all(s in ("succeeded", "skipped") for s in dep_states):
                    continue

                ok_when, when_note = self._when_ok(run_id, step.get("when"), ctx)
                if not ok_when:
                    fields: Dict[str, Any] = {"state": "skipped",
                                              "reason": "when 条件不满足"}
                    if when_note:
                        fields["when_error"] = when_note
                    self._set_step(run_id, name, fields)
                    pending.remove(name)
                    progressed = True
                    continue

                self._set_step(run_id, name, {"state": "running", "started": time.time()})
                if step.get("foreach"):
                    # 续跑：已成功的分片不再重提（否则 resume 把副作用做两遍）
                    prev_items = None
                    if suffix:
                        prev_items = (self._runs[run_id]["steps"].get(name)
                                      or {}).get("items")
                    try:
                        ok, result, detail = self._execute_foreach(
                            run_id, name, step, ctx, suffix, prev_items)
                    except Exception as e:  # noqa: BLE001 - 配置错误不能把线程打死
                        # 以前这里没包 try：foreach 配错（非 list / 超 max）直接抛，
                        # 线程退出后 run 永远停在 running。现在明确失败。
                        self._set_step(run_id, name, {
                            "state": "failed",
                            "error": {"code": "fanout_error", "message": str(e)},
                            "ended": time.time()})
                        ctx["steps"][name] = {"state": "failed", "result": None}
                        failed = True
                        pending.remove(name)
                        progressed = True
                        continue
                    if ok:
                        self._set_step(run_id, name, {
                            "state": "succeeded", "result": result,
                            "items": detail, "ended": time.time()})
                        ctx["steps"][name] = {"state": "succeeded", "result": result}
                    else:
                        self._set_step(run_id, name, {
                            "state": "failed", "items": detail,
                            "error": {"code": "fanout_failed",
                                      "message": "至少一个分片失败"},
                            "ended": time.time()})
                        ctx["steps"][name] = {"state": "failed", "result": None}
                        failed = True
                    try:
                        self._emit(run_id, step, result if ok else None, ctx)
                    except Exception as e:  # noqa: BLE001 - merge 配错要明确失败
                        self._set_step(run_id, name, {
                            "state": "failed",
                            "error": {"code": "emit_error", "message": str(e)}})
                        failed = True
                    pending.remove(name)
                    progressed = True
                    continue

                try:
                    params = self._resolve_params(step.get("params") or {}, ctx, run_id)
                    # 需要"看整轮运行成色"的步骤（日志官）由协调者注入只读快照：
                    # 步骤名 / 角色 / 依赖 / 终态 / 错误 / 是否降级，不含结果正文。
                    if step.get("with_run_state"):
                        params = dict(params or {})
                        params["_run"] = self._run_context(run_id, by_name)
                    # 回流重做的步骤要知道"上一轮为什么不过"，否则等于盲改
                    if (run["steps"].get(name) or {}).get("reflow_round"):
                        params = dict(params or {})
                        params["_reflow"] = dict(ctx.get("reflow") or {})
                    # 项目级并行口径落到每一次 LLM 工具调用；步骤自己显式给了就不覆盖。
                    # 只给 LLM 步骤：这两个键是 llm 层的参数，塞给别的 handler 会变成
                    # 非法关键字参数（如 DBManager.write(parallel_tools=1) 直接 TypeError，
                    # store 一失败整条流水线就 failed）。
                    # as_of 注入：只有步骤显式声明 `as_of: true` 才塞。全量塞会把
                    # 不认这个键的 handler 变成非法关键字参数（同 parallel_tools 的坑），
                    # 所以按步骤声明来；步骤自己给了就用步骤的，不覆盖。
                    if step.get("as_of") is True and ctx.get("as_of"):
                        params = dict(params or {})
                        params.setdefault("as_of", ctx["as_of"])
                    par = (spec.get("parallel") or {})
                    if isinstance(params, dict) and _is_llm_step(step):
                        params.setdefault("parallel_tools", par.get("tool_calls", 1))
                        params.setdefault("only_readonly", par.get("only_readonly", True))
                        # 收尾注入（WRAP_UP）：项目级开关随 spec 登记，这里只下发给 LLM 步骤。
                        # by_role 按 step.role → 步骤名 → capability 依次匹配，项目可按角色定制。
                        wrap = spec.get("wrap_up") or {}
                        if wrap.get("enabled"):
                            by_role = wrap.get("by_role") or {}
                            instr = (by_role.get(str(step.get("role") or ""))
                                     or by_role.get(str(step.get("name") or ""))
                                     or by_role.get(str(step.get("capability") or ""))
                                     or "")
                            params.setdefault("wrap_up", {
                                "enabled": True,
                                "reserve_rounds": wrap.get("reserve_rounds", 1),
                                "instruction": instr,
                            })
                except Exception as e:  # noqa: BLE001
                    task = {"state": "failed",
                            "error": {"code": "submit_error", "message": str(e)}}
                    if self._apply_result(run_id, name, step, task, ctx, pending):
                        failed = True
                    progressed = True
                    continue

                # 同波可并行，但参数引用了"同波还没落定"的步骤时必须等下一波：
                # 串行时这条约束自动满足，并行后不检查会读到兄弟步骤的空结果。
                if not self._refs_ready(step.get("params"), run_id):
                    continue
                batch.append((name, step, params))

            if batch:
                if self._run_concurrent(run_id, batch, ctx, pending, suffix,
                                        self._max_inflight(spec)):
                    failed = True
                progressed = True

            if not progressed:
                for name in pending:
                    self._set_step(run_id, name, {"state": "skipped",
                                                  "error": {"code": "deadlock",
                                                            "message": "依赖无法满足"}})
                pending.clear()
                failed = True

        # 流水线声明了 render_map：跑完再用**最终**终态覆盖一次调用框架图。
        # 日志官出图时 Reporter 还没跑，图上会写着"待跑"；这里补上真实结果。
        # 必须在 _finish 之前：否则客户端看到终态就去读 manifest，会读到旧哈希。
        if spec.get("render_map"):
            self._render_pipeline_map(run_id, by_name, spec)
        if spec.get("render_runtime"):
            self._render_runtime_trace(run_id, spec)
        if spec.get("render_flow"):
            self._render_pipeline_flow(run_id, spec)
        # 收口闸门：契约没过、或没长出知识，就不能报成功——只判 step succeeded 不够。
        contract = spec.get("contract")
        run_params = (self._runs.get(run_id) or {}).get("params") or {}
        hypotheses = spec.get("hypotheses") or run_params.get("hypotheses")
        if contract is not None or hypotheses:
            verdict = closure.check(contract, hypotheses)
            with self._lock:
                self._runs[run_id]["closure"] = verdict
            if not failed and not verdict["ok"]:
                failed = True
        self._finish(run_id, "failed" if failed else "succeeded")

    # ---------- 自动回流（判不过 → 打回上游重做，轮次封顶） ----------
    @staticmethod
    def _downstream(by_name: Dict[str, Dict[str, Any]], root_name: str) -> set:
        out, frontier = set(), [root_name]
        while frontier:
            cur = frontier.pop()
            for n, st in by_name.items():
                if cur in (st.get("depends_on") or []) and n not in out:
                    out.add(n)
                    frontier.append(n)
        return out

    def _try_reflow(self, run_id: str, gate: str, step: Dict[str, Any],
                    result: Any, ctx: Dict[str, Any], pending: List[str]) -> str:
        """审计/验收判不过时，把指定上游连同它的下游打回 pending 重做。

        返回 "reflowed"（已打回）/ "exhausted"（轮次用尽，按失败收口）/ "ignore"。

        只做"回流"，不做"决策"：触发哪个 verdict、回退到哪里、几轮封顶，全由
        pipeline 里的 `reflow` 声明；耗尽就停（标 reflow_exhausted），不烧下去。
        """
        spec = step.get("reflow") or {}
        target = spec.get("to")
        by_name = self._by_name.get(run_id) or {}
        if not target or target not in by_name:
            return "ignore"
        verdict = str((result or {}).get("verdict") or "").strip().lower()
        triggers = [str(x).lower() for x in (spec.get("on") or ["fail", "suspect"])]
        if verdict not in triggers:
            return "ignore"

        max_rounds = max(1, int(spec.get("max_rounds") or 1))
        run = self._runs[run_id]
        used = int((run.get("reflow") or {}).get(target) or 0)
        if used >= max_rounds:
            # 判不过且改不动：不假装通过，按失败收口，下游一律 upstream_failed
            self._set_step(run_id, gate, {
                "state": "failed",
                "error": {"code": "reflow_exhausted",
                          "message": f"回流 {used} 轮仍未通过（verdict={verdict}）"},
                "reflow_exhausted": True, "reflow_rounds": used})
            ctx.setdefault("steps", {})[gate] = {"state": "failed", "result": None}
            return "exhausted"

        used += 1
        run.setdefault("reflow", {})[target] = used
        reasons = (result or {}).get("reasons") or (result or {}).get("findings") or []
        ctx["reflow"] = {"round": used, "from": gate, "verdict": verdict,
                         "reasons": reasons}
        self._set_step(run_id, gate, {"reflow_verdict": verdict, "reflow_rounds": used})

        reset = {target} | self._downstream(by_name, target)
        for n in reset:
            self._set_step(run_id, n, {"state": "pending", "result": None,
                                       "artifact": None, "error": None,
                                       "reflow_round": used})
            ctx.get("steps", {}).pop(n, None)
            ctx.get("refs", {}).pop(n, None)
            if n not in pending:
                pending.append(n)
        return "reflowed"

    # ---------- 结果引用化（长链不搬正文） ----------
    def _artifact_meta(self, run_id: str, name: str, result: Any) -> Dict[str, Any]:
        """给每个成功步骤一个可引用的句柄：ref / sha256 / bytes / summary。"""
        if isinstance(result, str):
            text = result
        else:
            try:
                text = json.dumps(result, ensure_ascii=False, sort_keys=True)
            except Exception:  # noqa: BLE001
                text = str(result)
        data = text.encode("utf-8", "replace")
        cap = int(os.environ.get("MULTI_AGENT_REF_SUMMARY_CHARS") or 200)
        return {
            "ref": f"{run_id}:{name}",
            "sha256": hashlib.sha256(data).hexdigest()[:16],
            "bytes": len(data),
            "summary": text[:cap] + ("…" if len(text) > cap else ""),
        }

    def _ref_body(self, run_id: str, name: str) -> str:
        """按需取正文（不放进每一步的 params）。超上限截断并说明，不静默变空。"""
        cap = int(os.environ.get("MULTI_AGENT_REF_MAX_CHARS") or 20000)
        run = self._runs.get(run_id) or {}
        result = ((run.get("steps") or {}).get(name) or {}).get("result")
        if result is None and self.db:
            try:
                rec = self.db.read("pipeline_runs", run_id) or {}
                result = (((rec.get("value") or {}).get("steps") or {}).get(name) or {}).get("result")
            except Exception:  # noqa: BLE001
                result = None
        if result is None:
            return ""
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        if len(text) > cap:
            return (text[:cap]
                    + f"\n…（已截断：原长 {len(text)} 字符，上限 {cap}；"
                      f"调 MULTI_AGENT_REF_MAX_CHARS 放宽）")
        return text

    def _resolve_params(self, params: Any, ctx: Dict[str, Any], run_id: str) -> Any:
        """先展开 `${refs.X.body}`（懒加载），再交给通用 `${...}` 解析。

        其余 `refs.X.summary/sha256/bytes/ref` 走 ctx，属于小字段，代价可忽略。
        """
        def walk(v: Any) -> Any:
            if isinstance(v, str):
                m = self._REF_BODY.fullmatch(v.strip())
                if m:
                    return self._ref_body(run_id, m.group(1))
                if "${refs." in v:
                    v = self._REF_BODY.sub(lambda mm: self._ref_body(run_id, mm.group(1)), v)
                return _resolve(v, ctx)
            if isinstance(v, dict):
                return {k: walk(x) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x) for x in v]
            return v

        return walk(params)

    _REF_BODY = re.compile(r"\$\{refs\.([A-Za-z0-9_]+)\.body\}")

    # ---------- 同波并行（可配；默认 1 = 与旧行为逐字等价） ----------
    def _max_inflight(self, spec: Dict[str, Any]) -> int:
        """同一波同时"在飞"的步骤数。

        多轮循环的轮次之间有数据依赖，轮间必须串行；能并行的只有同一波内
        互不依赖的步骤。所以这里配的不是"并行开关"，而是"在飞上限"。
        优先级：pipeline 的 `concurrency` > 项目 `parallel.waves` > 环境变量 > 1。
        后者是项目级声明（`Project.default_params["parallel"]`），不声明就是 1。
        """
        value = (spec or {}).get("concurrency")
        if value is None:
            value = ((spec or {}).get("parallel") or {}).get("waves")
        if value is None:
            value = os.environ.get("MULTI_AGENT_MAX_INFLIGHT") or 1
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 1

    # 步骤"已落定"（不会再产出结果）的终态；只有 pending/running 才算没落定。
    _SETTLED = ("succeeded", "failed", "skipped", "canceled", "timeout")

    def _refs_ready(self, value: Any, run_id: str) -> bool:
        """参数里引用的 `${steps.X...}` 必须都已落定，才允许进同一波。

        串行时这条约束是自动满足的；并行后不检查，会读到同波兄弟步骤的空结果。

        判据必须取运行期真实状态，不能用 ctx["steps"]：那是启动时的快照，
        运行期才被跳过/失败的步骤不在里面，会被误判成"永远没落定"，最后整步
        按 deadlock 收成 skipped——规范门禁失败时 report 仍要出"未拆包"报告，
        就踩在这里（step 先 skipped，report 再被引用守卫判死锁）。
        """
        names: set = set()

        def walk(v: Any) -> None:
            if isinstance(v, str):
                i = 0
                marker = "${steps."
                while True:
                    i = v.find(marker, i)
                    if i < 0:
                        return
                    j = i + len(marker)
                    k = j
                    while k < len(v) and (v[k].isalnum() or v[k] == "_"):
                        k += 1
                    names.add(v[j:k])
                    i = k
            elif isinstance(v, dict):
                for item in v.values():
                    walk(item)
            elif isinstance(v, (list, tuple)):
                for item in v:
                    walk(item)

        walk(value)
        if not names:
            return True
        with self._lock:
            steps = self._runs[run_id]["steps"]
            return all((steps.get(n) or {}).get("state") in self._SETTLED
                       for n in names)

    def _parent_task_id(self, run_id: str, step: Dict[str, Any]) -> Optional[str]:
        """父调用的 call_id 必须是 Hub task_id（harness 用 call_id 索引建图），
        不是步骤名；取第一个已完成依赖的 task_id，根步骤返回 None。"""
        steps = (self._runs.get(run_id) or {}).get("steps", {})
        for dep in step.get("depends_on") or []:
            tid = (steps.get(dep) or {}).get("task_id")
            if tid:
                return str(tid)
        return None

    def _submit(self, step: Dict[str, Any], params: Dict[str, Any], run_id: str,
                name: str, suffix: str, *, wait: bool) -> Dict[str, Any]:
        key = f"{run_id}:{name}{suffix}"
        k = ((self._runs.get(run_id) or {}).get("steps", {}).get(name) or {}).get("reflow_round")
        if k:
            key += f":k{k}"      # 回流重做必须换键，否则 create 直接返上一轮旧回执
        g = ((self._runs.get(run_id) or {}).get("steps", {}).get(name) or {}).get("guard_retries")
        if g:
            key += f":g{g}"      # guard 重跑本步同理：不换键就拿回上一轮的不足量回执
        try:
            if (self._runs.get(run_id) or {}).get("params", {}).get("out_dir") and isinstance(params, dict):
                params = dict(params)
                params.setdefault("_harness", {
                    "run_id": run_id,
                    "parent_call_id": self._parent_task_id(run_id, step) or name,
                    "from_role": "coordinator"})
            return self.client.submit(
                step["capability"], step["action"], params,
                timeout_s=float(step.get("timeout_s") or 300),
                wait=wait, max_retries=int(step.get("max_retries") or 0),
                idempotency_key=key,
            )
        except Exception as e:  # noqa: BLE001
            return {"state": "failed",
                    "error": {"code": "submit_error", "message": str(e)}}

    # ---------- 防偷懒闸门（纯代码判定，不调模型） ----------
    def _guard_spec_of(self, step: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """取出并校验步骤的 guard 声明；配错直接抛（建 run 时就暴露）。

        `guard: false` / `guard: true` 是"关掉 / 用默认"，不是配错，直接返回 None。
        """
        raw = (step or {}).get("guard")
        if raw is None or raw is False or raw is True:
            return None
        name = (step or {}).get("name")
        if isinstance(raw, str):
            if raw.strip().lower() in ("off", "false", "none", "0", "no"):
                return None
            raw = {"preset": raw}
        if not isinstance(raw, dict):
            raise ValueError(f"步骤 {name} 的 guard 必须是对象或预设名（nonempty/complete/strict）")
        spec = _guard_normalize(raw)
        if not spec:
            raise ValueError(f"步骤 {name} 的 guard 为空或预设名不存在")
        for key in ("required", "sources", "forbid", "checks"):
            val = spec.get(key)
            if val is not None and not isinstance(val, list):
                raise ValueError(f"步骤 {name} 的 guard.{key} 必须是数组")
        for key in ("min", "target"):
            val = spec.get(key)
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, (int, str)):
                raise ValueError(f"步骤 {name} 的 guard.{key} 必须是整数或 ${...} 模板")
            if isinstance(val, str) and "${" not in val:
                raise ValueError(f"步骤 {name} 的 guard.{key} 不是数字：{val!r}")
        on_fail = spec.get("on_fail")
        if on_fail is not None and str(on_fail).lower() not in ("fail", "reflow", "retry"):
            raise ValueError(f"步骤 {name} 的 guard.on_fail 只能是 fail / reflow / retry")
        return spec

    def _guard_check(self, run_id: str, name: str, step: Dict[str, Any],
                     result: Any, ctx: Dict[str, Any],
                     params: Optional[Dict[str, Any]] = None
                     ) -> Optional[Dict[str, Any]]:
        """跑 guard；返回判定结果（None 表示这一步被显式关掉了）。

        默认对所有步骤生效（auto）：结果不能是 None/空串，能从步骤参数推断出
        目标条数时按条数判。判定写进步骤的 `guard` 字段，`status` 里能直接看到。
        """
        if not self._guard.enabled(step):
            return None
        raw = step.get("guard")
        if raw is not None and raw is not True:
            try:
                raw = _resolve(raw, ctx)      # 支持 min: "${params.target_count}"
            except Exception:  # noqa: BLE001 - 模板展开失败按原样判，不阻断
                raw = step.get("guard")
        shadow = dict(step)
        shadow["guard"] = raw
        try:
            verdict = self._guard.check(shadow, result, ctx, params=params)
        except Exception as e:  # noqa: BLE001 - 判定器自身出错也必须留痕且不放行
            verdict = {"ok": False, "verdict": "missing", "code": "guard_error",
                       "message": f"guard 执行异常：{type(e).__name__}: {e}"}
        if verdict is not None:
            self._set_step(run_id, name, {"guard": verdict})
        return verdict

    def _guard_fail(self, run_id: str, name: str, step: Dict[str, Any], result: Any,
                    verdict: Dict[str, Any], ctx: Dict[str, Any],
                    pending: List[str]) -> bool:
        """guard 判不过的处置；返回"是否让 run 失败"。

        三种处置（`on_fail`）：
        · retry  —— 本步骤重新排队，最多 `max_retries` 次（不重跑上游）；
        · reflow —— 打回 `reflow.to` 指定的上游，轮次沿用 `reflow.max_rounds`；
        · fail   —— 直接收口。**没有"降级成估算"这一档**。
        未声明 `on_fail` 时：有 reflow 声明就走 reflow，否则 fail。
        """
        spec = self._guard_spec_of(step) or {}
        action = str(spec.get("on_fail") or "").lower()
        if not action:
            action = "reflow" if step.get("reflow") else "fail"
        findings = verdict.get("findings") or []
        reasons = [str(f.get("message") or "") for f in findings] or \
                  [str(verdict.get("message") or "")]
        mark = {"ok": verdict.get("ok"), "verdict": verdict.get("verdict"),
                "message": verdict.get("message"), "findings": findings[:20]}

        if action == "retry":
            used = int((self._runs[run_id]["steps"].get(name) or {}).get("guard_retries") or 0)
            budget = max(1, int(spec.get("max_retries") or 1))
            if used < budget:
                self._set_step(run_id, name, {
                    "state": "pending", "result": None, "artifact": None,
                    "error": None, "guard_retries": used + 1, "guard": mark})
                ctx.get("steps", {}).pop(name, None)
                ctx.get("refs", {}).pop(name, None)
                if name not in pending:
                    pending.append(name)
                return False
            action = "fail"      # 重试预算用完：收口，不假装通过

        if action == "reflow" and step.get("reflow"):
            # 先把证据落下（结果 + guard 结论），再打回上游；否则重做后原证据就没了
            self._set_step(run_id, name, {"state": "succeeded", "result": result,
                                          "guard": mark, "guard_failed": True,
                                          "ended": time.time()})
            ctx["steps"][name] = {"state": "succeeded", "result": result}
            if name in pending:
                pending.remove(name)
            if self._try_reflow(run_id, name, step,
                                {"verdict": "fail", "reasons": reasons},
                                ctx, pending) == "exhausted":
                return True
            return False

        self._set_step(run_id, name, {
            "state": "failed",
            "error": {"code": "guard_failed",
                      "message": f"guard 判定 {verdict.get('verdict')}：{verdict.get('message')}",
                      "verdict": verdict.get("verdict"),
                      "findings": findings[:20]},
            "guard": mark, "ended": time.time()})
        ctx["steps"][name] = {"state": "failed", "result": None}
        if name in pending:
            pending.remove(name)
        return True

    def _apply_result(self, run_id: str, name: str, step: Dict[str, Any],
                      task: Dict[str, Any], ctx: Dict[str, Any],
                      pending: List[str],
                      params: Optional[Dict[str, Any]] = None) -> bool:
        """把一次任务回执落到步骤与上下文；返回是否失败。串行/并行共用一份。"""
        if task.get("state") == "succeeded":
            result = task.get("result")
            # ★ 防偷懒闸门：结果先过 guard，过了才允许合并通道 / 落 succeeded。
            # 放在 _emit 之前——否则"只做了一半"的中间结果已经污染共享通道，
            # 下游读到的是脏数据，再判也判不回来。
            guard_verdict = self._guard_check(run_id, name, step, result, ctx, params)
            if guard_verdict is not None and not guard_verdict.get("ok"):
                return self._guard_fail(run_id, name, step, result, guard_verdict,
                                        ctx, pending)
            try:
                self._emit(run_id, step, result, ctx)   # 先合并通道，再放行下游
            except Exception as e:  # noqa: BLE001
                self._set_step(run_id, name, {
                    "state": "failed",
                    "error": {"code": "emit_error", "message": str(e)}})
                ctx["steps"][name] = {"state": "failed", "result": None}
                if name in pending:
                    pending.remove(name)
                return True
            meta = self._artifact_meta(run_id, name, result)
            self._set_step(run_id, name, {"state": "succeeded", "result": result,
                                          "artifact": meta,
                                          "task_id": task.get("id"),
                                          "ended": time.time()})
            self._note_degraded(run_id, name, result)
            ctx["steps"][name] = {"state": "succeeded", "result": result}
            ctx.setdefault("refs", {})[name] = dict(meta)
            if name in pending:
                pending.remove(name)      # 先移出，回流时才加得回来
            if step.get("reflow"):
                if self._try_reflow(run_id, name, step, result, ctx, pending) == "exhausted":
                    return True      # 判不过且改不动 → 让 run 按失败收口
            return False
        self._set_step(run_id, name, {
            "state": "failed", "task_id": task.get("id"),
            "error": task.get("error") or {"code": "unknown", "message": "失败"},
            "ended": time.time()})
        ctx["steps"][name] = {"state": "failed", "result": None}
        if name in pending:
            pending.remove(name)
        return True

    def _run_concurrent(self, run_id: str, batch: List[tuple], ctx: Dict[str, Any],
                        pending: List[str], suffix: str, limit: int) -> bool:
        """在 limit 个额度内跑一批同波就绪步骤，并按**声明顺序**落结果。"""
        queue = list(batch)
        inflight: List[tuple] = []
        results: Dict[str, tuple] = {}
        terminal = ("succeeded", "failed", "canceled", "timeout")

        def fill() -> None:
            while queue and len(inflight) < limit:
                name, step, params = queue.pop(0)
                inflight.append((name, step,
                                 self._submit(step, params, run_id, name, suffix,
                                              wait=False)))

        fill()
        peak = len(inflight)          # 同时在飞的峰值，用来证明并行确实生效
        while inflight:
            still: List[tuple] = []
            for name, step, task in inflight:
                tid = task.get("id")
                cur = task
                if tid:
                    try:
                        cur = self.client.task(tid)
                    except Exception:  # noqa: BLE001 - 查询失败先留在飞
                        still.append((name, step, task))
                        continue
                if cur.get("state") in terminal:
                    results[name] = (step, cur)
                else:
                    still.append((name, step, task))
            inflight = still
            fill()
            peak = max(peak, len(inflight))
            if inflight:
                time.sleep(0.05)

        # 观测：并行是否真的发生要能核对（文档曾声称并行、实际串行过）。
        if self.db:
            try:
                self.db.append("pipeline_events", {
                    "run_id": run_id, "kind": "wave",
                    "steps": [b[0] for b in batch], "limit": limit,
                    "inflight_peak": peak, "parallel": peak > 1,
                    "ts": time.time(),
                })
            except Exception:  # noqa: BLE001 - 观测失败不影响编排
                pass

        failed = False
        for name, step, _params in batch:      # 声明顺序 → 通道合并可复现
            st, task = results[name]
            if self._apply_result(run_id, name, st, task, ctx, pending, _params):
                failed = True
        return failed


    # ---------- 断点续跑（对应 LangGraph 的 checkpointer） ----------
    def resume(self, run_id: str, *, force: bool = False) -> Dict[str, Any]:
        """从落库的运行状态续跑：已成功的步骤不重做，只补未完成的。

        `running` 只在 `force=True` 时允许（进程崩溃遗留的 run；正常在跑的直接拒绝，
        防双跑）。每次 resume 递增 `resume_count`，重跑步骤用新的幂等键
        （`run_id:step:r{n}`）——否则会命中旧任务、拿回旧的失败回执，等于没重跑。
        """
        with self._lock:
            run = self._runs.get(run_id)
            if run is None and self.db:
                rec = self.db.read("pipeline_runs", run_id)
                if rec.get("found"):
                    run = copy.deepcopy(rec["value"])
                    self._runs[run_id] = run
            if run is None:
                raise KeyError(f"没有这个 run：{run_id}")
            original_run = copy.deepcopy(run)
            state = run.get("state")
            if state not in TERMINAL + ("paused",) and not (state == "running" and force):
                raise ValueError(f"run {run_id} 还在 {state}，不能 resume"
                                 "（确认进程已退出后传 force=True）")
            spec = run.get("pipeline_spec") or PIPELINES.get(run.get("pipeline") or "")
            if not spec:
                raise ValueError(f"流水线已不存在：{run.get('pipeline')}")
            run["resume_count"] = int(run.get("resume_count") or 0) + 1
            #: 续跑会重跑未完成步骤并产生新 task_id；把旧 task_id 记进 superseded，
            #: closeout 读事件时排除，避免「历史尝试 + 续跑尝试」重复计费。
            steps = run.get("steps") or {}
            old_ids = []
            for n, st in steps.items():
                st = st or {}
                if st.get("state") in ("succeeded", "skipped"):
                    continue
                tid = st.get("task_id")
                if tid:
                    old_ids.append(str(tid))
                #: foreach 分片的 task_id 只写在 steps[n]["items"]（steps[n]["task_id"]
                #: 从不写入）；失败/超时/续跑的分片不领取旧事件，旧分片 task_id 也要
                #: 记进 superseded，否则 resume 后 closeout 会把历史尝试重复计费。
                for it in (st.get("items") or []):
                    if not isinstance(it, dict) or it.get("state") in ("succeeded", "skipped"):
                        continue
                    it_id = it.get("task_id")
                    if it_id:
                        old_ids.append(str(it_id))
            run["superseded"] = sorted(set(run.get("superseded") or []) | set(old_ids))
            run["state"] = "running"
            run["updated"] = time.time()
            snap = copy.deepcopy(run)
        try:
            self._persist(snap, strict=True)
        except Exception:
            with self._lock:
                self._runs[run_id] = original_run
            raise
        threading.Thread(target=self._execute,
                         args=(run_id, copy.deepcopy(spec)),
                         kwargs={"resume": True},
                         name=f"run-{run_id}-resume", daemon=True).start()
        return self._snapshot(run_id)

    # ---------- 通道（对应 LangGraph 的 state channel + reducer） ----------
    def _emit(self, run_id: str, step: Dict[str, Any], result: Any,
              ctx: Dict[str, Any]) -> None:
        """把步骤结果按 `emit.merge` 合并进共享通道，下游用 `${channels.xxx}` 取。

        `emit` 可写字符串（通道名）或对象：
        `{"channel": "news", "path": "events", "merge": "append"}`
        merge：`replace`（默认）/ `append`（列表追加）/ `sum`（数值累加）/ `merge`（dict 合并）。
        """
        spec = step.get("emit")
        if not spec or result is None:
            return
        if isinstance(spec, str):
            spec = {"channel": spec}
        channel = (spec.get("channel") or "").strip()
        if not channel:
            raise ValueError(f"步骤 {step['name']} 的 emit 缺少 channel")
        merge = str(spec.get("merge") or "replace").lower()
        value = result
        if spec.get("path"):
            value = _lookup({"result": result}, f"result.{spec['path']}")
        with self._lock:
            run = self._runs[run_id]
            channels = run.setdefault("channels", {})
            channels[channel] = _merge_value(channels.get(channel), value, merge)
            ctx["channels"] = dict(channels)
            snap = copy.deepcopy(run)
        self._persist(snap)

    # ---------- 动态扇出（对应 LangGraph 的 Send） ----------
    def _execute_foreach(self, run_id: str, name: str, step: Dict[str, Any],
                         ctx: Dict[str, Any], suffix: str = "",
                         prev: Optional[List[Dict[str, Any]]] = None
                         ) -> tuple[bool, Any, List[Dict[str, Any]]]:
        """按列表把一步展开成 N 个并行任务，全部结束后按序收结果。

        `foreach: {"from": "${params.commodities}", "as": "item", "max": 20}`
        —— 列表里每项注入 ctx 的同名变量（默认 `item`），params 照常写 `${item}`。
        `suffix` 是 resume 的重跑后缀（首次为空），保证续跑不会命中旧任务。
        `prev` 是上一次的 `items` 明细：**已成功的分片直接复用、不再提交**
        （否则续跑会把有副作用的分片重做一遍）。
        """
        spec = step.get("foreach") or {}
        items = _resolve(spec.get("from"), ctx)
        if isinstance(items, str):
            items = [s for s in items.split(",") if s.strip()]
        if not isinstance(items, list):
            raise ValueError(f"步骤 {name} 的 foreach.from 必须解析成列表（当前 {type(items).__name__}）")
        limit = int(spec.get("max") or 20)
        if len(items) > limit:
            raise ValueError(f"步骤 {name} 的扇出 {len(items)} 超过上限 {limit}")
        if not items:
            return True, [], []          # 空列表：立即完成，不空等 timeout
        as_name = spec.get("as") or "item"

        # 上一次已成功的分片（按 index 对齐；给了新列表就不再复用旧的）
        done: Dict[int, Dict[str, Any]] = {}
        for it in (prev or []):
            if not isinstance(it, dict) or it.get("state") != "succeeded":
                continue
            idx = it.get("index")
            if isinstance(idx, int) and 0 <= idx < len(items):
                done[idx] = it

        submitted: Dict[int, str] = {}
        for idx, item in enumerate(items):
            if idx in done:
                continue             # 已成功，不重提
            sub_ctx = dict(ctx)
            sub_ctx[as_name] = item
            sub_ctx["index"] = idx
            params = _resolve(step.get("params") or {}, sub_ctx)
            if (self._runs.get(run_id) or {}).get("params", {}).get("out_dir") and isinstance(params, dict):
                params = dict(params)
                params.setdefault("_harness", {
                    "run_id": run_id,
                    "parent_call_id": self._parent_task_id(run_id, step) or name,
                    "from_role": "coordinator", "item_index": idx})
            try:
                task = self.client.submit(
                    step["capability"], step["action"], params,
                    timeout_s=float(step.get("timeout_s") or 300), wait=False,
                    max_retries=int(step.get("max_retries") or 0),
                    idempotency_key=f"{run_id}:{name}:{idx}{suffix}")
                submitted[idx] = task.get("id")
            except Exception as e:  # noqa: BLE001
                return False, None, [{"index": idx, "state": "failed",
                                      "error": {"code": "submit_error", "message": str(e)}}]

        ids = [tid for tid in submitted.values() if tid]
        timeout = float(step.get("timeout_s") or 300) + 30
        deadline = time.time() + timeout
        tasks: Dict[str, Dict[str, Any]] = {}
        while time.time() < deadline:
            try:
                tasks = {tid: self.client.task(tid) for tid in ids if tid}
            except Exception:  # noqa: BLE001 - 轮询期间网络抖动继续等
                tasks = {}
            if tasks and all(t.get("state") in TERMINAL_TASK for t in tasks.values()):
                break
            time.sleep(0.2)

        detail: List[Dict[str, Any]] = []
        results: List[Any] = []
        ok_all = True
        for idx in range(len(items)):
            if idx in done:                      # 复用上次成功结果，顺序不变
                old = done[idx]
                detail.append({"index": idx, "task_id": old.get("task_id"),
                               "state": "succeeded", "result": old.get("result"),
                               "reused": True})
                results.append(old.get("result"))
                continue
            tid = submitted.get(idx)
            task = tasks.get(tid) or {}
            state = task.get("state") or "timeout"
            if state != "succeeded":
                ok_all = False
            detail.append({"index": idx, "task_id": tid, "state": state,
                           "result": task.get("result")})
            if state == "succeeded":
                results.append(task.get("result"))
        return ok_all, results, detail

    def _when_ok(self, run_id: str, when: Optional[Dict[str, Any]],
                 ctx: Optional[Dict[str, Any]] = None
                 ) -> tuple[bool, Optional[str]]:
        """条件判定，返回 `(是否满足, 不满足的原因)`。

        `when` 整体支持 `${...}` 插值，`path` 也可以带参数，例如
        `{"path": "result.by_commodity.${params.commodity}.major", "op": "gt"}`。

        以前会静默判 False、把下游整条链跳过的情况现在都会留痕：
        · 列表/字典与数字比（`result.events > 0` 是最常见写法）→ 按 `len()` 比；
        · `value: "${params.threshold}"` 没插值 → 用 ctx 展开；
        · 路径取不到值 → 写 `when_error`，区分"条件为假"与"路径写错"；
        · 类型不可比 → 以前 `except TypeError: return False` 一声不响，
          现在把原因写进步骤的 `when_error`，至少能看见"为什么没跑"。
        """
        if not when:
            return True, None
        if ctx is not None:
            when = _resolve(when, ctx)
        path = _as_text(when.get("path", ""))
        with self._lock:
            step = self._runs[run_id]["steps"].get(when.get("step", ""), {})
        value = _lookup(step, path)
        target = when.get("value")
        op = when.get("op", "truthy")
        if op == "exists":
            return value is not None, None
        if op in ("truthy", "", None):
            if isinstance(value, (list, dict, str)):
                ok = bool(len(value))
            else:
                ok = value is not None and bool(value)
            return ok, (None if ok else self._missing_note(value, path, op))
        # 容器 vs 数字：按长度比（`events > 0` 的语义就是"有没有事件"）
        if isinstance(value, (list, dict)) and _is_num(target):
            value = len(value)
        elif isinstance(target, (list, dict)) and _is_num(value):
            target = len(target)
        try:
            if op == "gt":
                ok = value is not None and value > target
            elif op == "gte":
                ok = value is not None and value >= target
            elif op == "lt":
                ok = value is not None and value < target
            elif op == "lte":
                ok = value is not None and value <= target
            elif op == "eq":
                ok = value == target
            elif op == "ne":
                ok = value != target
            else:
                return False, f"未知条件运算符 op={op!r}"
        except TypeError:
            return False, (f"{path}={value!r} 与 {target!r} 类型不可比"
                           f"（op={op}）")
        return ok, (None if ok else self._missing_note(value, path, op))

    @staticmethod
    def _missing_note(value: Any, path: str, op: Any) -> Optional[str]:
        """条件为假时区分"值本身就是假"与"路径根本不存在"。"""
        if value is not None:
            return None
        return f"路径 {path!r} 取不到值（op={op}）"

    # ---------- 状态 ----------
    def _set_step(self, run_id: str, name: str, fields: Dict[str, Any]) -> None:
        with self._lock:
            run = self._runs[run_id]
            run["steps"].setdefault(name, {}).update(fields)
            run["updated"] = time.time()
            snap = copy.deepcopy(run)
        self._persist(snap)

    def _step_state(self, run_id: str, name: str) -> str:
        with self._lock:
            return self._runs[run_id]["steps"].get(name, {}).get("state", "pending")

    def _skip_step(self, run_id: str, name: str, code: str, message: str) -> None:
        self._set_step(run_id, name, {"state": "skipped",
                                      "error": {"code": code, "message": message}})

    def _note_degraded(self, run_id: str, name: str, result: Any) -> None:
        """步骤"跑完了但没拿到东西"必须留痕。

        以前 `fetch_news` 未配置时回执是 `{"degraded": true, "reason": ...}`，
        步骤算 succeeded、run 算 succeeded，链路上一个字都不提——新闻其实没采到。
        这里把它记进 run["warnings"]，`status` 能看到；报告侧如需展示，
        由调用方读取 run.warnings 一并产出。
        """
        if not isinstance(result, dict):
            return
        if not (result.get("degraded") or result.get("no_source")):
            return
        reason = str(result.get("reason") or "步骤返回 degraded")
        with self._lock:
            run = self._runs[run_id]
            warnings = run.setdefault("warnings", [])
            if any(w.get("step") == name for w in warnings):
                return
            warnings.append({"step": name, "reason": reason})
            run["updated"] = time.time()
            snap = copy.deepcopy(run)
        self._persist(snap)

    @staticmethod
    def _allows_skipped(step: Dict[str, Any], skipped_deps: List[str]) -> bool:
        """依赖被跳过时这一步能不能继续。

        `run_on_skipped` 三种写法：
        · 布尔/字符串真值 → 任一依赖跳过都放行（兼容旧配置）；
        · 列表（如 `["review"]`）→ **所有**被跳过的依赖都必须在列内，少一个都不放行；
        · 缺省/空 → 不放行。
        """
        allow = step.get("run_on_skipped")
        if isinstance(allow, (list, tuple, set)):
            allowed = {str(x) for x in allow}
            return all(d in allowed for d in skipped_deps)
        return bool(allow)

    @staticmethod
    def _should_rerun(step: Dict[str, Any]) -> bool:
        """resume 时这一步要不要重排。

        只有两类"跳过"可以不重做：`succeeded`，以及 when 条件不满足（本轮就该跳过）。
        被上游失败/跳过的连坐（`upstream_failed` / `upstream_skipped`）与依赖死锁
        必须重排 —— 它们没执行过，留着会让续跑后的 run 假成功。
        """
        state = step.get("state")
        if state == "succeeded":
            return False
        if state == "skipped":
            code = (step.get("error") or {}).get("code")
            return code in ("upstream_failed", "upstream_skipped", "deadlock")
        return True

    def _finish(self, run_id: str, state: str) -> None:
        """收尾：先把审计结论摘出来，再定终态。

        规则：流程本身失败 → `failed`；流程跑通但审计判 fail/suspect → `degraded`
        （**结果可看但不可直接用**，这正是审计官存在的意义）；其余 → `succeeded`。
        """
        with self._lock:
            run = self._runs[run_id]
            audit_step = run["steps"].get("audit") or {}
            audit_result = audit_step.get("result") or {}
            verdict = audit_result.get("verdict")
            run["audit"] = {
                "level": (run.get("params") or {}).get("audit_level"),
                "verdict": verdict,
                "severity": audit_result.get("severity"),
                "counts": audit_result.get("counts"),
                "findings": (audit_result.get("findings") or [])[:20],
                "step_state": audit_step.get("state"),
            }
            # 防偷懒闸门的汇总：哪几步判不过、判成什么，终态里一眼能看到。
            guard_hits = [{"step": n, "verdict": (s.get("guard") or {}).get("verdict"),
                           "message": (s.get("guard") or {}).get("message")}
                          for n, s in run["steps"].items()
                          if (s.get("guard") or {}).get("ok") is False]
            if guard_hits:
                run["guard"] = {"failed": guard_hits, "count": len(guard_hits)}
            final_state = state
            if state == "succeeded" and verdict in ("fail", "suspect"):
                final_state = "degraded"
            run["state"] = final_state
            run["updated"] = time.time()
            snap = copy.deepcopy(run)
        self._persist(snap)
        self._closeout(run_id)

    def _closeout(self, run_id: str) -> None:
        """收尾图/账：有 out_dir 才做；失败只记 warning，不改 run 终态。"""
        run = self._snapshot(run_id)
        out_dir = (run.get("params") or {}).get("out_dir")
        if not out_dir:
            return
        try:
            from .harness import write_closeout
            from .harness.ingest import ledger_from_events, ledger_from_steps, policy_from_spec

            # 动态图（run_graph）的 run 刻意不进 PIPELINES：执行器用的是
            # run["pipeline_spec"]，收尾也必须同源，否则 policy 退回 max_calls=1
            spec = run.get("pipeline_spec") or PIPELINES.get(run.get("pipeline") or "") or {}
            events: List[Dict[str, Any]] = []
            if self.db:
                try:
                    got = self.db.tail("harness:%s" % run_id, limit=1000)
                    events = [it.get("payload") or {} for it in (got.get("items") or [])]
                except Exception:  # noqa: BLE001 - 没有事件流就退回步骤快照
                    events = []
            superseded = {str(x) for x in (run.get("superseded") or [])}
            if superseded:
                events = [e for e in events
                          if str(e.get("call_id") or "") not in superseded]
            led = (ledger_from_events(events) if events
                   else ledger_from_steps(run.get("steps") or {}, spec))
            res = write_closeout(led, out_dir,
                                 subject=run.get("pipeline") or run_id,
                                 run_id=run_id, policy=policy_from_spec(spec))
            with self._lock:
                self._runs[run_id]["closeout"] = {
                    "json": res.get("json"), "md": res.get("md"),
                    "graph": res.get("graph"), "chart": res.get("chart"),
                    "summary": res.get("summary"), "limits": res.get("limits"),
                    "warnings": res.get("warnings") or [],
                }
                snap = copy.deepcopy(self._runs[run_id])
            self._persist(snap)
        except Exception as exc:  # noqa: BLE001 - 收尾失败不能改 run 结论
            with self._lock:
                self._runs[run_id].setdefault("warnings", []).append(
                    {"step": "closeout", "reason": f"{type(exc).__name__}: {exc}"})
                snap = copy.deepcopy(self._runs[run_id])
            self._persist(snap)

    def _persist(self, run: Dict[str, Any], *, strict: bool = False) -> bool:
        """把 run 快照写入 DB；失败不再静默吞掉。

        - 普通 checkpoint 失败：保留内存状态、记录错误与待补写 run_id，
          由后台重试线程补写；下一次成功写入会清掉 pending。
        - `strict=True`（start/resume 的初始快照）：失败直接抛错，调用方回滚。
        - 返回是否写入成功。
        """
        if not self.db:
            return True
        run_id = str(run.get("run_id") or "")
        try:
            self.db.write("pipeline_runs", run_id, run)
            self.db.append("pipeline_events", {
                "run_id": run_id, "state": run["state"],
                "pipeline": run["pipeline"], "ts": run["updated"],
            })
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            with self._persist_lock:
                st = self._persist_status
                st["ok"] = False
                st["error"] = err
                st["failures"] = int(st.get("failures") or 0) + 1
                st["last_attempt"] = time.time()
                if strict:
                    # start/resume 失败会回滚内存 run，不能把已回滚的 run 留在
                    # unsaved 里让后台线程反复重试一个不存在的状态。
                    st["pending"] = bool(st.get("unsaved"))
                else:
                    st["pending"] = True
                    if run_id and run_id not in st["unsaved"]:
                        st["unsaved"].append(run_id)
            with self._lock:
                cur = self._runs.get(run_id)
                if isinstance(cur, dict):
                    cur["persistence_error"] = err
            if strict:
                raise RuntimeError(f"run 快照落盘失败：{err}") from e
            self._wake_flush()
            return False
        with self._persist_lock:
            st = self._persist_status
            now = time.time()
            st["ok"] = True
            st["last_attempt"] = now
            st["last_success"] = now
            st["error"] = ""
            st["failures"] = 0
            if run_id in st["unsaved"]:
                st["unsaved"] = [x for x in st["unsaved"] if x != run_id]
            st["pending"] = bool(st["unsaved"])
        return True

    def flush_pending(self) -> Dict[str, Any]:
        """重试所有待补写的 run 快照，返回当前落盘状态。"""
        with self._persist_lock:
            ids = list(self._persist_status.get("unsaved") or [])
        for rid in ids:
            with self._lock:
                cur = self._runs.get(rid)
                snap = copy.deepcopy(cur) if isinstance(cur, dict) else None
            if snap is None:
                with self._persist_lock:
                    self._persist_status["unsaved"] = [
                        x for x in self._persist_status["unsaved"] if x != rid]
                continue
            snap.pop("persistence_error", None)
            self._persist(snap, strict=False)
        return self.persistence_status()

    def persistence_status(self) -> Dict[str, Any]:
        with self._persist_lock:
            return copy.deepcopy(self._persist_status)

    def _wake_flush(self) -> None:
        with self._persist_lock:
            if self._flush_thread is not None and self._flush_thread.is_alive():
                return
            self._flush_thread = threading.Thread(
                target=self._flush_loop, name="persist-retry", daemon=True)
            self._flush_thread.start()

    def _flush_loop(self) -> None:
        delay = 2.0
        while True:
            with self._persist_lock:
                st = self._persist_status
                if not st.get("pending"):
                    self._flush_thread = None
                    return
                fails = int(st.get("failures") or 0)
            time.sleep(min(delay * max(1, fails), 30.0))
            self.flush_pending()
            delay = min(delay * 1.5, 30.0)

    def _snapshot(self, run_id: str) -> Dict[str, Any]:
        with self._lock:
            out = copy.deepcopy(self._runs[run_id])
        out["persistence"] = self.persistence_status()
        return out

    def _render_pipeline_map(self, run_id: str, by_name: Dict[str, Dict[str, Any]],
                             spec: Dict[str, Any]) -> None:
        """把最终调用框架图写到 `<params.out_dir>/pipeline_map.png`。

        图不是交付硬门槛：失败只记 warning，不影响 run 终态与报告。
        """
        try:
            out_dir = (self._snapshot(run_id).get("params") or {}).get("out_dir")
            if not out_dir:
                return
            from .observability.pipeline_map import refresh_manifest, render_run

            render_run(self._run_context(run_id, by_name),
                       os.path.join(str(out_dir), "pipeline_map.png"),
                       title=f"调用框架图 · {spec.get('name') or ''}")
            refresh_manifest(str(out_dir))   # 图重画后同步 manifest/checksums
        except Exception as exc:  # noqa: BLE001 - 画图失败不能改 run 结论
            with self._lock:
                run = self._runs[run_id]
                run.setdefault("warnings", []).append(
                    {"step": "pipeline_map", "reason": f"{type(exc).__name__}: {exc}"})
                snap = copy.deepcopy(run)
            self._persist(snap)

    def _render_runtime_trace(self, run_id: str, spec: Dict[str, Any]) -> None:
        """用框架 RuntimeTrace 统一落盘角色/模型调用与费用。

        角色可能是外部 DSH worker：它在 Hub task result 里带 `_hub_usage`。
        这里不关心角色实现，只按框架的 UsageLedger 记账和出图。
        """
        try:
            snap = self._snapshot(run_id)
            out_dir = (snap.get("params") or {}).get("out_dir")
            if not out_dir:
                return
            from .observability.runtime_trace import RuntimeTrace

            trace = RuntimeTrace(str(out_dir), title=f"运行追踪 · {spec.get('name') or ''}",
                                 profile=False, atexit_enabled=False).start()
            for name, step in (snap.get("steps") or {}).items():
                started, ended = step.get("started"), step.get("ended")
                trace.record_agent_call(
                    capability=step.get("capability") or "",
                    action=step.get("action") or "",
                    duration_ms=int((ended - started) * 1000) if started and ended else 0,
                    ok=step.get("state") in ("succeeded", "degraded", "skipped"),
                    error=((step.get("error") or {}).get("message") if isinstance(step.get("error"), dict) else ""),
                )
                result = step.get("result")
                usage = result.get("_hub_usage") if isinstance(result, dict) else None
                if isinstance(usage, dict):
                    trace.record_model_call({
                        "caller": usage.get("role") or step.get("capability") or name,
                        "model": usage.get("model") or "",
                        "provider": usage.get("provider") or "",
                        "usage": usage.get("usage") or {},
                        "role": usage.get("role") or step.get("capability") or name,
                        "task_id": step.get("task_id"),
                        "role_session_id": usage.get("sessionId"),
                    })
            trace.finish()
        except Exception as exc:  # noqa: BLE001 - 观测失败不影响 run 终态
            with self._lock:
                run = self._runs[run_id]
                run.setdefault("warnings", []).append(
                    {"step": "runtime_trace", "reason": f"{type(exc).__name__}: {exc}"})
                out = copy.deepcopy(run)
            self._persist(out)

    def _render_pipeline_flow(self, run_id: str, spec: Dict[str, Any]) -> None:
        """把 Coordinator/Hub 的 task/result 写成框架统一消息流（JSON + Mermaid）。"""
        try:
            snap = self._snapshot(run_id)
            out_dir = (snap.get("params") or {}).get("out_dir")
            if not out_dir:
                return
            from .observability.flow import FlowTrace

            flow = FlowTrace.from_pipeline_run(snap, spec)
            flow.save_json(str(out_dir) + "/flow.json")
            with open(str(out_dir) + "/flow.mmd", "w", encoding="utf-8") as f:
                f.write(flow.render_mermaid())
            try:
                flow.render(str(out_dir) + "/flow.jpg")
            except Exception:
                pass  # 没有中文字体时仍保留 JSON/Mermaid
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                run = self._runs[run_id]
                run.setdefault("warnings", []).append(
                    {"step": "flow", "reason": f"{type(exc).__name__}: {exc}"})
                out = copy.deepcopy(run)
            self._persist(out)

    def _run_context(self, run_id: str, by_name: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """给日志官一类步骤的只读运行快照（零 token、不含结果正文）。

        为什么不把 `ctx["steps"]` 整个塞进 params：上游结果可能有几万字，
        过 Hub 一次就翻倍；日志官只需要"哪一步失败/跳过/降级、为什么"。
        """
        with self._lock:
            run = copy.deepcopy(self._runs[run_id])
        steps: List[Dict[str, Any]] = []
        for name, meta in by_name.items():
            rec = run["steps"].get(name) or {}
            result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
            steps.append({
                "name": name,
                "capability": meta.get("capability"),
                "action": meta.get("action"),
                "depends_on": list(meta.get("depends_on") or []),
                "state": rec.get("state", "pending"),
                "error": rec.get("error"),
                "reason": rec.get("reason"),
                "when_error": rec.get("when_error"),
                "degraded": bool(result.get("degraded")),
                "degraded_reason": result.get("reason"),
            })
        return {"run_id": run_id, "pipeline": run.get("pipeline"),
                "state": run.get("state"),
                "as_of": (run.get("params") or {}).get("as_of"),
                "params": {k: v for k, v in (run.get("params") or {}).items()
                           if not str(k).startswith("_")},
                "steps": steps,
                "warnings": run.get("warnings") or []}


class CoordinatorAgent:
    """把 Coordinator 挂成一个 Agent（capability=coordinator）。"""

    def __init__(self, hub_url: str, token: Optional[str] = None,
                 db: Optional[DBClient] = None):
        self.coord = Coordinator(hub_url, token=token, db=db)

    def attach(self, runtime) -> None:
        runtime.add_handler("coordinator", "start", self._start)
        runtime.add_handler("coordinator", "status", self._status)
        runtime.add_handler("coordinator", "runs", self._runs)
        runtime.add_handler("coordinator", "resume", self._resume)
        runtime.add_handler("coordinator", "notify", self._notify)
        runtime.add_handler("coordinator", "import", self._import)

    def _start(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        run = self.coord.start(params["pipeline"], params.get("params") or {})
        return {"run_id": run["run_id"], "state": run["state"]}

    def _status(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        return self.coord.status(params["run_id"])

    def _runs(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self.coord.list_runs(limit=int(params.get("limit") or 20))

    def _notify(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        """Agent 主动上报（可选）：写进 pipeline_events，不阻塞主链路。"""
        if self.coord.db:
            self.coord.db.append("pipeline_events", {
                "run_id": params.get("run_id"), "step": params.get("step"),
                "status": params.get("status"), "payload": params.get("payload"),
                "ts": time.time(), "source": ctx.get("agent_id"),
            })
        return {"ok": True}

    def _import(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        """导入外部编排器已经完成的 run；只登记，不重新派发。"""
        return self.coord.import_run(params.get("run"))

    def _resume(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        """断点续跑：给 run_id，已成功的步骤不重做。

        `force` 必须透传：CLI 的 `pipeline --resume --force` 提交的就是这个字段，
        以前这里直接丢掉，导致崩溃遗留的 running run 传了 force 也救不回来。
        """
        run = self.coord.resume(params["run_id"],
                                force=bool(params.get("force", False)))
        return {"run_id": run["run_id"], "state": run["state"]}


def _is_num(x: Any) -> bool:
    """是不是真正的数字（bool 不算，`True > 0` 这种比较没意义）。"""
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _lookup(root: Any, path: str) -> Any:
    cur = root
    for part in [p for p in path.split(".") if p]:
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
    return cur


_VAR = re.compile(r"\$\{([^{}]+)\}")


def _as_text(v: Any) -> str:
    """嵌入字符串时把取值转成文本；取不到按空串（不写 "None"）。"""
    return "" if v is None else str(v)


def _resolve(value: Any, ctx: Dict[str, Any]) -> Any:
    """代入 `${...}`。

    两种形态：
    · 整串就是一个变量（`"${steps.build.result}"`）→ 直接返回原值，类型不丢；
    · 变量嵌在字符串里（`"${params.commodity}:latest"`，或
      `"${steps.build.result.results.${params.commodity}.balance}"`）→ 由内向外逐层展开，
      展开后若整串恰好是变量，仍返回原值。

    最多展开 10 层，防自引用死循环；嵌入变量取不到值时按空串处理。
    """
    if isinstance(value, str) and "${" in value:
        text = value
        for _ in range(10):
            if text.startswith("${") and text.endswith("}") and text.count("${") == 1:
                return _lookup(ctx, text[2:-1])
            new = _VAR.sub(lambda m: _as_text(_lookup(ctx, m.group(1))), text)
            if new == text:
                return text
            text = new
        return text
    if isinstance(value, dict):
        return {k: _resolve(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, ctx) for v in value]
    return value


def _merge_value(current: Any, incoming: Any, how: str) -> Any:
    """通道合并（对应 LangGraph 的 reducer）：replace / append / sum / merge。

    并行分支写同一通道时靠它合并，而不是各自约定 key 再让下游猜。
    配错就报错（类型不符不静默放过），步骤会以 `emit_error` 失败。
    """
    how = (how or "replace").lower()
    if how == "replace":
        return incoming
    if how == "append":
        base = current if isinstance(current, list) else ([] if current is None else [current])
        add = incoming if isinstance(incoming, list) else [incoming]
        return base + add
    if how == "sum":
        if incoming is None:
            return current
        if isinstance(incoming, bool) or not isinstance(incoming, (int, float)):
            raise ValueError(f"emit.merge=sum 只接受数值（当前 {type(incoming).__name__}）")
        if current is None:
            return incoming
        if isinstance(current, bool) or not isinstance(current, (int, float)):
            raise ValueError(f"emit.merge=sum 的通道已有非数值（当前 {type(current).__name__}）")
        return current + incoming
    if how == "merge":
        if not isinstance(incoming, dict):
            raise ValueError(f"emit.merge=merge 只接受对象（当前 {type(incoming).__name__}）")
        base = dict(current) if isinstance(current, dict) else {}
        base.update(incoming)
        return base
    raise ValueError(f"emit.merge 不支持 {how!r}（replace/append/sum/merge）")
