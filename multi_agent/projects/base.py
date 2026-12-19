"""项目扩展点：一个项目 = 角色表 + 流水线 + 审计口径 + 新闻源 + 报告器。

为什么要有这一层
----------------
框架（Hub / Coordinator / DBManager / 审计引擎）不该认识"期货平衡表"或"股票 MATT"。
项目方只继承 `Project`，声明五件事，框架负责把它们变成可运行的东西：

1. `roles`      —— 本项目的 capability/action 表（Agent 注册什么，就能接什么活）
2. `pipeline`   —— DAG（沿用框架的步骤语法，可直接塞进 PIPELINES）
3. `audit_project` —— 审计官用哪套 profile（balance_sheet / stock / bond / 自定义）
4. `news()`     —— 新闻采集官（`NewsCollector`），没有就返回 None
5. `reporter()` —— 报告器（`Reporter`），没有就返回 None

框架侧只做三件事：登记、把角色表变成 Agent manifest、把流水线塞进 PIPELINES。

新增一个项目的三种姿势
----------------------
- **只声明**：写好 roles / pipeline / audit_project，handlers 全继承默认（返回 degraded 说明），
  可以先让流水线跑通、把审计接上，再逐步填实现；
- **覆写 `handlers()`**：真正执行你项目里的脚本（本地或经 `runner` 远程执行都行）；
- **覆写 `news()` / `reporter()`**：换新闻源、换报告模板，流水线本身不用改。

继承层次（对应仓库里三个实现）：

    Project
      ├─ FuturesBalanceProject   （BalanceAI：A/B/T/F/Q/E/J + 平衡表流水线）
      ├─ StockMattProject        （stocks_matt_report：M1..M5 + 新闻采集官）
      └─ 你的项目（只需覆写自己那几项）

不继承也能用：`Project` 是普通类，`ProjectRegistry` 只要求"有 name/roles"这两样。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

Handler = Callable[[Dict[str, Any], Dict[str, Any]], Any]

#: 项目级并行参数的**唯一口径**：不声明就是全串行。
#: - waves：同一波最多几个步骤同时在飞（Coordinator 的 `_max_inflight` 读它）
#: - tool_calls：同轮 tool_call 的最大并发数（llm 层读，1=串行）
#: - only_readonly：只并发只读工具（写工具永远保序）
#: - evaluate_workers：研究评估的并发数（1=串行）
PARALLEL_DEFAULTS: Dict[str, Any] = {
    "waves": 1, "tool_calls": 1, "only_readonly": True, "evaluate_workers": 1,
}
_PARALLEL_BOUNDS = {"waves": (1, 32), "tool_calls": (1, 8), "evaluate_workers": (1, 16)}

#: 收尾注入（WRAP_UP）：工具轮次快用完时，框架不再给工具，逼模型给结论。
#: 不接时现状是「超限截断」——前面查了一大堆证据，最后一步没有结论，钱白花。
#: - enabled：项目是否启用（**默认关**，与 parallel 同一套“不声明就不改行为”的口径）
#: - reserve_rounds：预留几轮收口（剩余轮次 <= 它时开始收，0 表示最后一轮才收）
#: - by_role：按角色定制收尾指令（键 = step.role 或 capability，值 = 一句话要求）
WRAP_UP_DEFAULTS: Dict[str, Any] = {"enabled": False, "reserve_rounds": 1, "by_role": {}}

#: 动态图执行（plan_graph）：允许把模型画的图交给 coordinator 跑。
#: - enabled：**默认关**——动态图 = 执行路径不可预知，属于“项目显式开启”的典型
#: - max_depth / max_width：图的深度与每波宽度硬上限（画宽图会把 inflight 打满）
PLAN_GRAPH_DEFAULTS: Dict[str, Any] = {"enabled": False, "max_depth": 4, "max_width": 4}
_WRAP_BOUNDS = (0, 3)
_PLAN_BOUNDS = {"max_depth": (1, 16), "max_width": (1, 32)}


def normalize_wrap_up(raw: Any = None) -> Dict[str, Any]:
    """项目声明的 wrap_up 与默认值合并后校验：不合法直接抛，不静默降级。

    `wrap_up: true` 是“开、其余取默认”的简写（与 `parallel` 只收对象不同，
    因为这里最常用的写法就是开关本身）。
    """
    out = dict(WRAP_UP_DEFAULTS)
    if raw is None:
        return out
    if isinstance(raw, bool):
        out["enabled"] = raw
        return out
    if not isinstance(raw, dict):
        raise ValueError(f"wrap_up 必须是对象或 bool，当前 {type(raw).__name__}")
    for k, v in raw.items():
        if k == "enabled":
            out[k] = bool(v)
            continue
        if k == "reserve_rounds":
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"wrap_up.reserve_rounds 必须是整数，当前 {v!r}") from None
            lo, hi = _WRAP_BOUNDS
            if not lo <= n <= hi:
                raise ValueError(f"wrap_up.reserve_rounds 超出 [{lo}, {hi}]：{n}")
            out[k] = n
            continue
        if k == "by_role":
            if not isinstance(v, dict):
                raise ValueError(f"wrap_up.by_role 必须是对象，当前 {type(v).__name__}")
            out[k] = {str(a): str(b) for a, b in v.items() if str(a).strip()}
            continue
        raise ValueError(f"wrap_up 不支持 {k!r}，可用：{sorted(WRAP_UP_DEFAULTS)}")
    return out


def normalize_plan_graph(raw: Any = None) -> Dict[str, Any]:
    """项目声明的 plan_graph 与默认值合并后校验：不合法直接抛。"""
    out = dict(PLAN_GRAPH_DEFAULTS)
    if raw is None:
        return out
    if isinstance(raw, bool):
        out["enabled"] = raw
        return out
    if not isinstance(raw, dict):
        raise ValueError(f"plan_graph 必须是对象或 bool，当前 {type(raw).__name__}")
    for k, v in raw.items():
        if k == "enabled":
            out[k] = bool(v)
            continue
        if k not in _PLAN_BOUNDS:
            raise ValueError(f"plan_graph 不支持 {k!r}，可用：{sorted(PLAN_GRAPH_DEFAULTS)}")
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"plan_graph.{k} 必须是整数，当前 {v!r}") from None
        lo, hi = _PLAN_BOUNDS[k]
        if not lo <= n <= hi:
            raise ValueError(f"plan_graph.{k} 超出 [{lo}, {hi}]：{n}")
        out[k] = n
    return out


def normalize_parallel(raw: Any = None) -> Dict[str, Any]:
    """项目声明的 `parallel` 与默认值合并后校验：不合法直接抛，不静默降级。"""
    out = dict(PARALLEL_DEFAULTS)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise ValueError(f"parallel 必须是对象，当前 {type(raw).__name__}")
    for k, v in raw.items():
        if k == "only_readonly":
            out[k] = bool(v)
            continue
        if k not in _PARALLEL_BOUNDS:
            raise ValueError(f"parallel 不支持 {k!r}，可用：{sorted(PARALLEL_DEFAULTS)}")
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"parallel.{k} 必须是整数，当前 {v!r}") from None
        lo, hi = _PARALLEL_BOUNDS[k]
        if not lo <= n <= hi:
            raise ValueError(f"parallel.{k} 超出 [{lo}, {hi}]：{n}")
        out[k] = n
    return out


@dataclass
class RoleSpec:
    """一个 capability（角色）及其动作表。"""

    name: str
    actions: List[str]
    description: str = ""
    #: 这个角色要起几个 Agent（多个实例共用同一 capability，靠 Hub 轮询分流）。
    #: 全局覆盖写在 `config/limits.json` 的 `roles.overrides`，见 docs/LIMITS.md。
    instances: int = 1

    def to_manifest(self) -> Dict[str, Any]:
        """转成 Hub 注册用的 manifest 片段。"""
        return {"name": self.name, "actions": list(self.actions),
                "description": self.description, "instances": int(self.instances)}


class Project:
    """项目基类：声明式优先，实现可后补。

    子类最少只需要写 `name` 和 `roles`；其余留空即"该项目暂不支持"，
    调用方会拿到明确的 `degraded` 说明，而不是静默空跑。
    """

    name: str = "project"
    title: str = "未命名项目"
    description: str = ""
    roles: Sequence[RoleSpec] = ()
    # 流水线 DAG：{"name": "...", "description": "...", "steps": [...]}
    pipeline: Optional[Dict[str, Any]] = None
    # 审计官用哪套 profile；None 表示不审计
    audit_project: Optional[str] = None
    # 派单前的规划草图裁决用哪套口径（integrations/plan_profiles.py）。
    # None = 不声明，落到 default 兜底：DAG 闭合 + 每个子任务至少一条可机器判定的判据。
    # 也就是说**不接的技能也自动有「派单前必审」**，声明了才换成项目专属口径。
    plan_audit: Optional[str] = None
    # 流水线默认参数（可被调用方覆盖）
    # 注意：Project 不是 dataclass，这里不能写 field(default_factory=dict)，
    # 否则类属性会是一个 Field 对象，describe() 一读就 TypeError（角色项目尤其容易踩）。
    # 流水线默认参数（可被调用方覆盖）；并行口径写在 `default_params["parallel"]`，
    # 不写就是全串行（见模块级 `PARALLEL_DEFAULTS` / `normalize_parallel`）。
    default_params: Dict[str, Any] = {}
    # 额外流水线：同一项目提供多套流程（如"简版"与"多轮评议版"），install 时一并装入
    extra_pipelines: Sequence[Dict[str, Any]] = ()
    # 是否强制截止日：入 run 前必须显式给 as_of（生产/回测链不能悄悄跑成"今天"）。
    # install_pipelines 会据此给流水线注入 `"as_of": "required"`。
    requires_as_of: bool = False
    #: 模型用量归属：本项目的 DSH agent preset（一个项目可多个）
    usage_presets: Sequence[str] = ()
    #: 模型用量归属：DSH 定时任务标题/提示词里的项目标记
    usage_markers: Sequence[str] = ()

    # ---------------- 角色 / 协议 ----------------
    def parallel_config(self) -> Dict[str, Any]:
        """本项目声明的并行口径；没写 `parallel` 就是全串行（默认关）。"""
        return normalize_parallel((self.default_params or {}).get("parallel"))

    def wrap_up_config(self) -> Dict[str, Any]:
        """本项目声明的收尾注入口径；没写 `wrap_up` 就是关（默认关）。"""
        return normalize_wrap_up((self.default_params or {}).get("wrap_up"))

    def plan_graph_config(self) -> Dict[str, Any]:
        """本项目声明的动态图口径；没写 `plan_graph` 就是关（默认关）。"""
        return normalize_plan_graph((self.default_params or {}).get("plan_graph"))

    def role_specs(self) -> List[RoleSpec]:
        return [r if isinstance(r, RoleSpec) else RoleSpec(**r) for r in self.roles]

    def manifests(self, capabilities: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """Agent 注册时直接拿去用的 capability 列表。

        `capabilities` 给了就只注册这些角色（一个角色起多个进程时，用它切分）。
        """
        wanted = set(capabilities) if capabilities else None
        return [r.to_manifest() for r in self.role_specs()
                if wanted is None or r.name in wanted]

    def role_plan(self, limits: Optional[Any] = None) -> List[Dict[str, Any]]:
        """每个角色要几个 Agent、实例 id 怎么起。

        数量优先取 `config/limits.json` 的 `roles.overrides[capability]`，
        其次角色表里的 `RoleSpec.instances`，最后 `roles.default_instances`。
        """
        if limits is None:
            from ..limits import load_limits

            limits = load_limits()
        plan: List[Dict[str, Any]] = []
        for r in self.role_specs():
            count = limits.instances_for(r.name, r.instances)
            plan.append({
                "capability": r.name,
                "actions": list(r.actions),
                "description": r.description,
                "declared_instances": int(r.instances),
                "instances": count,
                "ids": [f"{r.name}-{i}" for i in range(1, count + 1)],
                "role_arg": f"{r.name}:{','.join(r.actions)}",
            })
        return plan

    def agent_plan(self, limits: Optional[Any] = None) -> Dict[str, Any]:
        """展开成"要起哪些 Agent 进程"的清单（每个实例一条）。

        `limits.roles.co_locate` 里的角色组会合到同一个 Agent 上
        （Worker 少时「采集官 + 管理员」一个进程就够）。组内实例数必须一致，
        否则不知道该起几个，直接报错而不是猜。
        """
        roles = self.role_plan(limits)
        if limits is None:
            from ..limits import load_limits

            limits = load_limits()
        groups = limits.roles.as_dict().get("co_locate") or []
        by_cap = {r["capability"]: r for r in roles}
        merged: List[str] = []
        agents: List[Dict[str, Any]] = []

        for group in groups:
            caps = [c for c in group if c in by_cap]
            if len(caps) < 2:
                continue
            counts = {by_cap[c]["instances"] for c in caps}
            if len(counts) != 1:
                raise ValueError("co_locate 组内实例数必须一致：" + ", ".join(
                    f"{c}×{by_cap[c]['instances']}" for c in caps))
            count = counts.pop()
            for i in range(1, count + 1):
                agents.append({
                    "id": f"{'+'.join(caps)}-{i}",
                    "capability": None,
                    "capabilities": list(caps),
                    "actions": {c: list(by_cap[c]["actions"]) for c in caps},
                    "roles_arg": ",".join(by_cap[c]["role_arg"] for c in caps),
                    "members": [f"{c}-{i}" for c in caps],
                })
            merged.extend(caps)

        for role in roles:
            if role["capability"] in merged:
                continue
            for agent_id in role["ids"]:
                agents.append({
                    "id": agent_id,
                    "capability": role["capability"],
                    "capabilities": [role["capability"]],
                    "actions": {role["capability"]: list(role["actions"])},
                    "roles_arg": role["role_arg"],
                    "members": [agent_id],
                })

        return {"project": self.name, "total": len(agents), "roles": roles,
                "agents": agents, "co_located": sorted(set(merged))}

    def capabilities(self) -> List[str]:
        return [r.name for r in self.role_specs()]

    def actions_for(self, capability: str) -> List[str]:
        for r in self.role_specs():
            if r.name == capability:
                return list(r.actions)
        return []

    # ---------------- 实现（默认"声明了但没实现"） ----------------
    def handlers(self) -> Dict[str, Dict[str, Handler]]:
        """{capability: {action: handler}}；默认空，即只有声明没有实现。"""
        return {}

    def register(self, runtime: Any) -> None:
        """把 handlers 挂到 AgentRuntime 上。"""
        for cap, actions in self.handlers().items():
            for action, fn in actions.items():
                runtime.add_handler(cap, action, fn)

    def news(self) -> Optional[Any]:
        """新闻采集官；返回 `NewsCollector` 实例或 None。"""
        return None

    def reporter(self) -> Optional[Any]:
        """报告器；返回 `Reporter` 实例或 None。"""
        return None

    # ---------------- 模型用量 ----------------
    def usage_summary(self, since: datetime, until: datetime, *,
                      sessions=None, node=None) -> Dict[str, Any]:
        """本项目自己的 DSH 会话模型用量（不含开发/其他会话）。

        子类声明 ``usage_presets`` / ``usage_markers``；未声明的项目返回 0。
        这是父类统一口径，应用层不应各自解析 DSH 会话日志。
        """
        from ..observability.project_usage import project_usage
        return project_usage(self, since, until, sessions=sessions, node=node)

    # ---------------- 自检 ----------------
    def _plan_audit_profile(self) -> str:
        """实际生效的草图裁决口径：没声明或名字没注册都落 default，并如实暴露。"""
        try:
            from ..integrations.plan_profiles import resolved_name
            return resolved_name(self.plan_audit)
        except Exception:  # noqa: BLE001 - 诊断输出不该被坏配置打断
            return "default"

    def describe(self) -> Dict[str, Any]:
        news = self.news()
        rep = self.reporter()
        try:
            roles = [{**{k: r[k] for k in ("capability", "actions", "description",
                                           "instances")}}
                     for r in self.role_plan()]
            total_agents = len(self.agent_plan()["agents"])
        except Exception:  # noqa: BLE001 - 诊断输出不该被坏限额配置打断
            roles = [{"capability": r.name, "actions": list(r.actions),
                      "description": r.description, "instances": int(r.instances)}
                     for r in self.role_specs()]
            total_agents = sum(int(r.instances) for r in self.role_specs())
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "roles": roles,
            "agents": total_agents,
            "pipeline": (self.pipeline or {}).get("name"),
            "pipeline_steps": [s.get("name") for s in (self.pipeline or {}).get("steps", [])],
            "pipelines": [p.get("name") for p in
                          ([self.pipeline] if self.pipeline else [])
                          + list(getattr(self, "extra_pipelines", ()) or ())
                          if p and p.get("name")],
            "audit_project": self.audit_project,
            "plan_audit": self.plan_audit,
            "plan_audit_profile": self._plan_audit_profile(),
            "news": getattr(news, "name", None),
            "reporter": getattr(rep, "name", None),
            "implemented": sorted(self.handlers().keys()),
            "default_params": dict(self.default_params or {}),
            "parallel": self.parallel_config(),
            # 开关的生效值：describe / 注册输出 / 运行快照都用这一份，
            # 运维不必去猜“这个项目到底开没开”（spec/switches.json 是规约）。
            "wrap_up": self.wrap_up_config(),
            "plan_graph": self.plan_graph_config(),
            "requires_as_of": bool(self.requires_as_of),
            "usage_presets": list(self.usage_presets),
            "usage_markers": list(self.usage_markers),
        }

    def validate(self) -> List[str]:
        """返回问题列表；空列表表示这个项目的声明是自洽的。"""
        problems: List[str] = []
        if not self.name or not self.name.strip():
            problems.append("name 不能为空")
        caps = self.capabilities()
        if not caps:
            problems.append("roles 不能为空（至少一个 capability）")
        if len(set(caps)) != len(caps):
            problems.append(f"capability 重名：{caps}")
        for cap in caps:
            if not self.actions_for(cap):
                problems.append(f"capability {cap} 没有 action")
        for r in self.role_specs():
            if isinstance(r.instances, bool) or not isinstance(r.instances, int):
                problems.append(f"角色 {r.name} 的 instances 必须是整数（当前 {r.instances!r}）")
            elif r.instances < 1:
                problems.append(f"角色 {r.name} 的 instances 至少为 1（当前 {r.instances}）")

        # 流水线里的 capability 必须在本项目角色表里（db / coordinator / auditor 除外）
        allowed = set(caps) | {"db", "coordinator", "auditor", "runner"}
        specs = ([self.pipeline] if self.pipeline else []) + list(self.extra_pipelines or [])
        for spec in specs:
            for step in (spec or {}).get("steps", []):
                cap = step.get("capability")
                if cap and cap not in allowed:
                    problems.append(
                        f"流水线 {spec.get('name')} 步骤 {step.get('name')} "
                        f"用了未声明的 capability：{cap}")

        # 开关必须**显式声明**：不写也是关（安全默认），但“继承时不知道开还是关”
        # 正是要治的病。有流水线的项目必须在 default_params 里写明 wrap_up / plan_graph
        # （口径见 spec/switches.json）；不写就是声明漏了，不靠默认值静默。
        if specs:
            for key in ("wrap_up", "plan_graph"):
                if key not in (self.default_params or {}):
                    problems.append(
                        f"default_params 缺 {key}：有流水线的项目必须显式声明"
                        f"（默认关，改法见 spec/switches.json）")
        return problems


class ProjectRegistry:
    """项目登记表（一个进程内一份）。"""

    def __init__(self) -> None:
        self._items: Dict[str, Project] = {}

    def register(self, project: Project, replace: bool = False) -> Project:
        key = project.name
        if key in self._items and not replace:
            raise ValueError(f"项目 {key} 已登记；要覆盖请传 replace=True")
        problems = project.validate()
        if problems:
            raise ValueError(f"项目 {key} 声明不自洽：" + "；".join(problems))
        self._items[key] = project
        return project

    def get(self, name: str) -> Project:
        if name not in self._items:
            raise KeyError(f"没有登记的项目 {name}；已登记：{sorted(self._items)}")
        return self._items[name]

    def names(self) -> List[str]:
        return sorted(self._items)

    def all(self) -> List[Project]:
        return [self._items[k] for k in self.names()]

    def describe_all(self) -> List[Dict[str, Any]]:
        return [p.describe() for p in self.all()]


REGISTRY = ProjectRegistry()


def register(project: Project, replace: bool = False) -> Project:
    return REGISTRY.register(project, replace=replace)


def install_pipelines(registry: Optional[ProjectRegistry] = None) -> List[str]:
    """把项目的流水线塞进框架的 PIPELINES，返回装进去的名字。"""
    from .. import pipelines as P

    reg = registry or REGISTRY
    added: List[str] = []
    for project in reg.all():
        if not project.pipeline:
            continue
        spec = dict(project.pipeline)
        spec.setdefault("project", project.name)
        # 项目级并行口径随流水线一起登记：没声明就是全串行（waves/tool_calls 均为 1）
        spec.setdefault("parallel", project.parallel_config())
        # 两个开关同parallel一样随流水线登记：coordinator 只读 spec，不必再回查项目。
        spec.setdefault("wrap_up", project.wrap_up_config())
        spec.setdefault("plan_graph", project.plan_graph_config())
        if getattr(project, "requires_as_of", False):
            spec.setdefault("as_of", "required")
        if project.audit_project:
            spec.setdefault("audit_project", project.audit_project)
        P.PIPELINES[spec["name"]] = spec
        added.append(spec["name"])
        for extra in getattr(project, "extra_pipelines", ()) or ():
            if not extra or not extra.get("name"):
                continue
            spec_extra = dict(extra)
            spec_extra.setdefault("project", project.name)
            spec_extra.setdefault("parallel", project.parallel_config())
            spec_extra.setdefault("wrap_up", project.wrap_up_config())
            spec_extra.setdefault("plan_graph", project.plan_graph_config())
            if getattr(project, "requires_as_of", False):
                spec_extra.setdefault("as_of", "required")
            if project.audit_project:
                spec_extra.setdefault("audit_project", project.audit_project)
            P.PIPELINES[spec_extra["name"]] = spec_extra
            added.append(spec_extra["name"])
    return added


class RoleProject(Project):
    """单角色项目基类：**一个项目 = 一个 capability = 一个 Agent**。

    为什么这么切
    ------------
    一个"项目"里塞采集、测算、开发、报告七八个角色，换一个采集源要动整包、
    想单独扩开发实例要全量部署、谁负责什么只能读 `roles` 列表。

    按角色切开之后，每个项目只声明自己那一个 capability，靠 Hub 的
    `capability + action` 路由和别人通讯；流水线（DAG）不属于任何角色，
    单独放 `projects/flows/`。这样：

        一个角色项目 = 一个进程 = 一个 Agent = 一份 handler
        一条编排     = 一串 capability 名，谁在线谁干活

    子类写三件事：`capability` / `actions` / `handlers()`。
    `pipeline` 恒为 None，`validate()` 就不会拿"编排引用了别人的 capability"判它不自洽。
    """

    capability: str = ""
    actions: Sequence[str] = ()
    role_description: str = ""
    pipeline = None
    audit_project = None

    @property
    def roles(self) -> Sequence["RoleSpec"]:  # type: ignore[override]
        return [RoleSpec(self.capability, list(self.actions), self.role_description)]

    def __init__(self) -> None:
        if not self.capability:
            raise ValueError(f"{type(self).__name__} 必须声明 capability")
        if not self.actions:
            raise ValueError(f"{type(self).__name__} 必须声明 actions")

    def handlers(self) -> Dict[str, Dict[str, Any]]:
        raise NotImplementedError

    def describe(self) -> Dict[str, Any]:
        out = super().describe()
        out["role_only"] = True
        out["pipeline"] = None
        return out

    def register(self, runtime: Any) -> None:
        """挂自己的业务动作；需要框架内置动作的角色覆写 `register_builtin`。"""
        super().register(runtime)
        self.register_builtin(runtime)

    def register_builtin(self, runtime: Any) -> None:
        """子类覆写：把框架实现的动作（审计/送审/模型通道等）挂上。"""