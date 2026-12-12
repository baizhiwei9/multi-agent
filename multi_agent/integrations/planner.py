"""任务拆解：目标 → 验收标准 → 票据（依赖图）→ 可跑的 pipeline。

为什么"通用"不靠模型灵感
----------------------
拆解的质量只由三件事决定：验收标准是否可判定、票据是否可独立验收、依赖边是否诚实。
这三件事都能用规则校验，所以框架可以通用，领域只是"该问哪几个问题"。

继承怎么用
----------
`PlanTemplate` 提供 `spec / tickets / pipeline` 三段与**全部校验**；子框架（stock、industry…）
只实现"这个领域要问哪几个问题 + 默认验收标准"。校验在基类，子类绕不过去——
继承的是纪律，不是自由度。

三条拒收（硬约束）
------------------
1. 验收标准含模糊词（合理/充分/…）或没有判定方式 → 拒；
2. 票据缺 produces / accept / check → 拒；
3. 一张票里问了两件事（出现"并且/同时/，以及"）→ 拒，拆开再说。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

ACTIONS = ["spec", "tickets", "pipeline", "templates", "build"]

VAGUE = ("合理", "充分", "较好", "适当", "显著改善", "差不多", "尽量", "尽可能",
         "酌情", "大概", "差不多就行", "看起来")
MULTI_Q = ("并且", "同时", "以及", "而且")
ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

TEMPLATES: Dict[str, type] = {}


# ---------------------------------------------------------------- spec
def spec(goal: Any, acceptance: Optional[Sequence[Any]] = None,
         out_of_scope: Optional[Sequence[str]] = None,
         deliverable: Optional[str] = None) -> Dict[str, Any]:
    """把目标变成可判定的验收标准；不可判定的直接拒。"""
    if isinstance(goal, dict):
        goal_text = str(goal.get("statement") or goal.get("goal") or "").strip()
    else:
        goal_text = str(goal or "").strip()
    errs: List[str] = []
    if not goal_text:
        errs.append("goal 必填（一句话，要能被判定做完没做完）")

    acc: List[Dict[str, Any]] = []
    if not acceptance:
        errs.append("acceptance 必填：至少一条可判定的验收标准")
    for i, a in enumerate(acceptance or []):
        item = {"statement": a, "judge": "rule"} if isinstance(a, str) else dict(a)
        text = str(item.get("statement") or "").strip()
        judge = str(item.get("judge") or "").strip()
        if not text:
            errs.append(f"acceptance[{i}] 缺 statement")
            continue
        hit = [w for w in VAGUE if w in text]
        if hit:
            errs.append(f"acceptance[{i}] 含模糊词 {hit}——不可判定，改写成可数/可跑的判据")
        if judge not in ("rule", "data"):
            errs.append(f"acceptance[{i}] 缺 judge（rule=脚本判 / data=取数判）；"
                        f"'人来感觉'不算可自动验收")
        acc.append({"statement": text, "judge": judge, "threshold": item.get("threshold")})

    if errs:
        return {"ok": False, "errors": errs}
    return {"ok": True,
            "spec": {"goal": goal_text, "acceptance": acc,
                     "out_of_scope": [str(x) for x in (out_of_scope or [])],
                     "deliverable": deliverable or "一份结论 + 证据 + 残差"}}


# ---------------------------------------------------------------- tickets
def _cycles(by_id: Dict[str, Dict[str, Any]]) -> List[str]:
    color: Dict[str, int] = {}
    errs: List[str] = []

    def visit(u: str, stack: List[str]) -> None:
        color[u] = 1
        for v in by_id[u].get("blocked_by") or []:
            if v not in by_id:      # 未知依赖已单独报错，这里跳过，别让校验器自己崩
                continue
            if color.get(v) == 1:
                errs.append("循环依赖：" + " → ".join(stack + [u, v]))
            elif color.get(v) is None:
                visit(v, stack + [u])
        color[u] = 2

    for n in by_id:
        if color.get(n) is None:
            visit(n, [])
    return errs


def tickets(spec_doc: Dict[str, Any], items: Optional[Sequence[Dict]] = None) -> Dict[str, Any]:
    """把规格切成票据，并校验：可独立验收、单问题、依赖诚实、无环。"""
    errs: List[str] = []
    if not spec_doc or not spec_doc.get("goal"):
        errs.append("缺少 spec（先调 spec）")
    out: List[Dict[str, Any]] = []
    seen = set()
    for i, raw in enumerate(items or []):
        tid = str(raw.get("id") or f"t{i + 1}")
        if not ID_RE.match(tid):
            errs.append(f"{tid}: id 只能字母数字下划线连字符")
        if tid in seen:
            errs.append(f"{tid}: id 重复")
        seen.add(tid)

        q = str(raw.get("question") or "").strip()
        if not q:
            errs.append(f"{tid}: 缺 question（这张票要回答的那一个问题）")
        multi = [w for w in MULTI_Q if w in q]
        if multi:
            errs.append(f"{tid}: 一张票只回答一个问题，检测到 {multi}——拆成两张")

        produces = raw.get("produces")
        if not produces:
            errs.append(f"{tid}: 缺 produces（产出什么字段/文件）")

        accept = raw.get("accept")
        if not accept:
            errs.append(f"{tid}: 缺 accept（怎么判它过）")
        elif isinstance(accept, str) and any(w in accept for w in VAGUE):
            errs.append(f"{tid}: accept 含模糊词——不可验收")
        elif isinstance(accept, dict) and not (accept.get("rule") or accept.get("key")):
            errs.append(f"{tid}: accept 需给 rule（脚本判）或 key+阈值（取数判）")

        check = raw.get("check") or {}
        if not (check.get("capability") and check.get("action")):
            errs.append(f"{tid}: 缺 check.capability/action（谁来干这张票）")

        out.append({
            "id": tid, "question": q, "produces": produces, "accept": accept,
            "blocked_by": [str(x) for x in (raw.get("blocked_by") or [])],
            "inputs": [str(x) for x in (raw.get("inputs") or [])],
            "check": dict(check), "weight": float(raw.get("weight") or 1.0),
        })

    by_id = {t["id"]: t for t in out}
    for t in out:
        for b in t["blocked_by"]:
            if b not in by_id:
                errs.append(f"{t['id']}: blocked_by {b} 不存在")
        for k in t["inputs"]:
            if not k.startswith("ext:") and not any(k in _produces_of(x) for x in out):
                errs.append(f"{t['id']}: inputs {k} 没有票负责产出（外部输入请写 ext:...）")
    errs += _cycles(by_id)

    # 孤岛只提示，不拒：有些票是"留档"性质
    depends_on_someone = {b for t in out for b in t["blocked_by"]}
    depended_by_someone = {t["id"] for t in out if t["blocked_by"]}
    islands = [t["id"] for t in out
               if t["id"] not in depends_on_someone and t["id"] not in depended_by_someone]

    if errs:
        return {"ok": False, "errors": errs}
    return {"ok": True, "spec": spec_doc, "tickets": out, "islands": islands,
            "leaves": [t["id"] for t in out
                       if not any(t["id"] in x["blocked_by"] for x in out)]}


def _produces_of(t: Dict[str, Any]) -> List[str]:
    p = t.get("produces")
    return [str(x) for x in (p if isinstance(p, (list, tuple)) else [p])]


# ---------------------------------------------------------------- pipeline
def pipeline(spec_doc: Dict[str, Any], ticket_doc: Dict[str, Any], *,
             name: str = "planned", audit_capability: str = "auditor",
             audit_action: str = "full",
             final_capability: Optional[str] = None,
             final_action: str = "verdict") -> Dict[str, Any]:
    """票据图 → 可跑 spec。叶子票同波并行；终审依赖全部叶子；审计可回流终审一次。"""
    ts = ticket_doc["tickets"]
    leaves = ticket_doc["leaves"]
    steps: List[Dict[str, Any]] = []
    for t in ts:
        chk = t.get("check") or {}
        steps.append({
            "name": t["id"],
            "capability": chk.get("capability"),
            "action": chk.get("action"),
            "params": dict(chk.get("params") or {}),
            "depends_on": list(t["blocked_by"]),
            "timeout_s": float(chk.get("timeout_s") or 600),
        })
    final_name = "verdict"
    steps.append({
        "name": final_name,
        "capability": final_capability or "adjudicate",
        "action": final_action,
        "params": {"goal": spec_doc.get("goal"),
                   "acceptance": spec_doc.get("acceptance"),
                   "evidence": {leaf: f"${{refs.{leaf}.summary}}" for leaf in leaves}},
        "depends_on": list(leaves),
    })
    steps.append({
        "name": "audit", "capability": audit_capability, "action": audit_action,
        "params": {"spec": spec_doc, "result": "${steps.verdict.result}"},
        "depends_on": [final_name],
        "reflow": {"to": final_name, "on": ["fail", "suspect"], "max_rounds": 1},
    })
    width = max(1, len([t for t in ts if not t["blocked_by"]]))
    return {"name": name, "description": f"拆解执行：{spec_doc.get('goal', '')}",
            "concurrency": width, "steps": steps}


# ---------------------------------------------------------------- 模板继承
class PlanTemplate:
    """通用拆解框架。子类只提供"这个领域该问哪几个问题 + 默认验收标准"。"""

    name = "generic"
    goal_hint = "把一件要交付的事拆成可独立验收的票"

    def acceptance(self, **ctx: Any) -> List[Dict[str, Any]]:
        return [
            {"statement": "每张票据都有明确产物，且产物可被下游读取", "judge": "rule"},
            {"statement": "每张票据都有可判定的验收条件（脚本或取数）", "judge": "rule"},
            {"statement": "最终结论给出证据、不确定项与残差", "judge": "data"},
        ]

    def out_of_scope(self, **ctx: Any) -> List[str]:
        return []

    def candidates(self, goal: str, **ctx: Any) -> List[Dict[str, Any]]:
        raise NotImplementedError("子框架要实现 candidates()")

    def build(self, goal: str, **ctx: Any) -> Dict[str, Any]:
        sp = spec(goal, acceptance=self.acceptance(**ctx),
                  out_of_scope=self.out_of_scope(**ctx))
        if not sp["ok"]:
            return sp
        tk = tickets(sp["spec"], self.candidates(goal, **ctx))
        if not tk["ok"]:
            return tk
        return {"ok": True, "template": self.name, "spec": sp["spec"],
                "tickets": tk["tickets"], "leaves": tk["leaves"],
                "pipeline": pipeline(sp["spec"], tk, name=f"{self.name}_plan",
                                     final_capability=ctx.get("final_capability"),
                                     final_action=ctx.get("final_action", "verdict"))}


class StockTemplate(PlanTemplate):
    """判股票：多空方向 + 置信度 + 失效条件；四个面各一张票。"""

    name = "stock"
    goal_hint = "判断某只股票在未来一段时间的方向与依据"

    def acceptance(self, **ctx: Any) -> List[Dict[str, Any]]:
        return [
            {"statement": "给出方向（多/空/中性）与置信度分档", "judge": "rule"},
            {"statement": "给出至少一条可观测的失效条件（什么情况算判断被推翻）", "judge": "rule"},
            {"statement": "每个维度结论都带数据窗口与来源", "judge": "data"},
        ]

    def candidates(self, goal: str, **ctx: Any) -> List[Dict[str, Any]]:
        return [
            {"id": "fundamental", "question": f"{goal}：基本面（盈利与估值）是否支持该方向",
             "produces": "fundamental_view", "accept": {"key": "rev_growth", "op": "ne"},
             "check": {"capability": "equity", "action": "fundamental", "params": {"goal": goal}}},
            {"id": "technical", "question": f"{goal}：技术面（趋势与量能）是否支持该方向",
             "produces": "technical_view", "accept": {"rule": "trend_vote in (up, down)"},
             "check": {"capability": "equity", "action": "technical", "params": {"goal": goal}}},
            {"id": "flow", "question": f"{goal}：资金面（主力与北向）是否支持该方向",
             "produces": "flow_view", "accept": {"key": "net_inflow", "op": "ne"},
             "check": {"capability": "equity", "action": "flow", "params": {"goal": goal}}},
            {"id": "risk", "question": f"{goal}：风险面（事件与流动性）是否足以推翻该方向",
             "produces": "risk_view", "accept": {"rule": "risk_flags is list"},
             "check": {"capability": "equity", "action": "risk", "params": {"goal": goal}}},
        ]


class IndustryTemplate(PlanTemplate):
    """判行业：强弱排序 + 驱动 + 证伪条件；景气/资金/估值/政策各一张票。"""

    name = "industry"
    goal_hint = "判断某个行业未来一段时间的相对强弱与驱动"

    def acceptance(self, **ctx: Any) -> List[Dict[str, Any]]:
        return [
            {"statement": "给出行业强弱排序（相对基准的超额）", "judge": "data"},
            {"statement": "给出驱动因素排序，每条都写证伪条件", "judge": "rule"},
            {"statement": "说明样本窗口与基准（不得用单一指数替代）", "judge": "rule"},
        ]

    def candidates(self, goal: str, **ctx: Any) -> List[Dict[str, Any]]:
        return [
            {"id": "prosperity", "question": f"{goal}：景气度（量价与订单）是否走强",
             "produces": "prosperity_view", "accept": {"key": "prosperity_delta", "op": "ne"},
             "check": {"capability": "industry", "action": "prosperity", "params": {"goal": goal}}},
            {"id": "flow", "question": f"{goal}：资金流（行业 ETF 净申购）是否转为流入",
             "produces": "flow_view", "accept": {"key": "etf_net", "op": "ne"},
             "check": {"capability": "industry", "action": "flow", "params": {"goal": goal}}},
            {"id": "valuation", "question": f"{goal}：估值分位是否提供了安全边际",
             "produces": "valuation_view", "accept": {"key": "pe_pct", "op": "gte", "value": 0},
             "check": {"capability": "industry", "action": "valuation", "params": {"goal": goal}}},
            {"id": "policy", "question": f"{goal}：政策与外部冲击是否改变行业逻辑",
             "produces": "policy_view", "accept": {"rule": "policy_events is list"},
             "check": {"capability": "industry", "action": "policy", "params": {"goal": goal}}},
            {"id": "ranking", "question": f"{goal}：相对基准的强弱排序与超额是多少",
             "produces": "ranking_view", "accept": {"key": "excess_return", "op": "ne"},
             "inputs": ["prosperity_view", "flow_view", "valuation_view", "policy_view"],
             "blocked_by": ["prosperity", "flow", "valuation", "policy"],
             "check": {"capability": "industry", "action": "ranking", "params": {"goal": goal}}},
        ]


def register_template(cls: type) -> type:
    TEMPLATES[cls.name] = cls
    return cls


for _cls in (PlanTemplate, StockTemplate, IndustryTemplate):
    register_template(_cls)


def build(template: str, goal: str, **ctx: Any) -> Dict[str, Any]:
    cls = TEMPLATES.get(template)
    if not cls:
        return {"ok": False, "error": f"未知模板：{template}",
                "available": sorted(TEMPLATES)}
    return cls().build(goal, **ctx)


def templates() -> Dict[str, Any]:
    return {"ok": True, "templates": [
        {"name": k, "hint": v.goal_hint} for k, v in sorted(TEMPLATES.items())
    ]}


def register(runtime: Any) -> None:
    runtime.add_handler("planner", "spec", lambda p, c: spec(
        p.get("goal"), p.get("acceptance"), p.get("out_of_scope"), p.get("deliverable")))
    runtime.add_handler("planner", "tickets", lambda p, c: tickets(
        p.get("spec") or {}, p.get("items")))
    runtime.add_handler("planner", "pipeline", lambda p, c: pipeline(
        p.get("spec") or {}, p.get("tickets") or {}, name=p.get("name") or "planned"))
    runtime.add_handler("planner", "build", lambda p, c: build(
        p.get("template") or "generic", p.get("goal") or "",
        **(p.get("ctx") or {})))
    runtime.add_handler("planner", "templates", lambda p, c: templates())