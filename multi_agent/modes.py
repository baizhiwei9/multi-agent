"""三种运行模式：插件（plugin）/ 独立（standalone）/ 管理面板（panel）。

同一个框架壳，三种交付形态。差别不在「能做什么」，而在**谁持有会话、谁点任务、
人在哪一环**——把这三件事写清楚，比再堆一层配置有用。

    plugin     宿主（DSH / Harness / Claude Code）是主体：它持会话、持模型 Key、
               按需调用我们的技能与角色。本框架不常驻、不自派任务，交出的是
               「能力包」，不是一个服务。
    standalone 本框架是主体：`serve` 起 Hub、`agent` 起席位进程、`coordinator`
               按 DAG 派活。任务由 CLI / HTTP 提交，无人值守，适合定时与流水线。
    panel      人回到环里：起一个管理应用（`multi-agent panel`），页面上看得见
               Agent / 角色 / 技能 / 知识库 / 模型及挂载关系，能认领空闲角色、派活、
               临时建角色。底座仍是 Hub，所以认领与派活都落成真实的 Hub 任务。

为什么单独抽一层而不是三个 if
----------------------------
模式决定的是**约束**，不是开关：插件模式不许起后台循环；面板模式下模型没配
就不许派活（否则人点了按钮、任务派出去、跑到席位才发现没 Key）。约束写在
`MODES[*].rules`，CLI 与面板共用同一份判断，避免两边口径漂移。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class Mode:
    name: str
    title: str
    owner: str                 # 谁持有会话与模型
    entry: str                 # 入口命令
    dispatch: str              # 任务从哪来
    human_in_loop: str
    needs_hub: bool
    transport: str = ""        # 对外入口形态：宿主内嵌 / MCP / HTTP 页面
    fits: List[str] = field(default_factory=list)
    rejects: List[str] = field(default_factory=list)
    rules: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "title": self.title, "owner": self.owner,
            "entry": self.entry, "dispatch": self.dispatch,
            "human_in_loop": self.human_in_loop, "needs_hub": self.needs_hub,
            "transport": self.transport,
            "fits": list(self.fits), "rejects": list(self.rejects),
            "rules": list(self.rules),
        }


MODES: Dict[str, Mode] = {
    "plugin": Mode(
        name="plugin", title="插件模式",
        owner="宿主（DSH / Harness / Claude Code）持有会话与模型 Key",
        entry="被宿主加载：skills/ + manifest（无独立进程）",
        dispatch="宿主在自己进程内直接调用；不经过 MCP、不开端口",
        human_in_loop="宿主侧对话里，人跟宿主说话",
        needs_hub=False,
        transport="宿主内嵌（无服务、无端口）",
        fits=["把能力挂进别人的 Agent 宿主", "一次问答式调用", "不给对方部署服务端"],
        rejects=["需要常驻定时任务", "需要跨机多 Agent 协作", "需要人管理角色/额度"],
        rules=["不得起后台循环或常驻端口",
               "模型与 Key 由宿主提供，本框架不读 llm.json",
               "技能按宿主工具名映射，映射不上标不可用（不静默失败）"],
    ),
    "standalone": Mode(
        name="standalone", title="独立模式（MCP server）",
        owner="本框架持有：Hub + 席位进程 + 流水线",
        entry="multi-agent mcp-server（stdio MCP）/ serve / agent / coordinator",
        dispatch="外部客户端经 MCP 调工具派活；也支持 CLI / HTTP / DAG",
        human_in_loop="人不在环里，只在出事时看日志与 trace",
        needs_hub=True,
        transport="MCP（stdio 或挂在 Hub 上的远程工具）",
        fits=["定时流水线（日报、盘后结算）", "跨机多 Agent 协作", "无人值守的长任务"],
        rejects=["需要临时加人/改角色", "需要看着谁在忙再派活"],
        rules=["对外入口是 MCP 工具：客户端看到的是 capability/action，不是编排",
               "角色集合启动时写死，改角色要重启席位",
               "任务必须带 capability/action，调度不猜",
               "失败按重试/降级走，不静默吞"],
    ),
    "panel": Mode(
        name="panel", title="管理模式 / 面板模式（含园区视图）",
        owner="本框架起园区面板，人在页面上管多个入驻公司/部门",
        entry="multi-agent panel --profile <profile>.yaml | --workspace <workspace>.yaml",
        dispatch="人在面板上派活 / 空闲 Agent 认领 / 定时模板派活",
        human_in_loop="人在环里：看得见清单与挂载，点按钮派活",
        needs_hub=True,
        transport="HTTP 管理页（人在这里点）",
        fits=["先看清有多少 Agent/角色/技能/知识库/模型再决定怎么用",
              "临时建角色、临时派活", "把空闲角色拿出来干活",
              "多个公司/部门挂到同一张园区视图上"],
        rejects=["纯无人值守（该用 standalone）", "宿主内嵌（该用 plugin）"],
        rules=["模型未配置的角色不可派活：面板直接拦，不派到席位才失败",
               "同一角色同时只能被一个 Agent 占用（认领是原子的）",
               "知识库可挂 Agent / 角色 / 技能三级，取并集，角色级优先",
               "一次派活 = 一轮：费用按角色与轮次从 usage 账本汇总",
               "面板改动写 overlay，不改原 YAML（可回滚、可 diff）"],
    ),
}

DEFAULT_MODE = "standalone"


def get_mode(name: Optional[str]) -> Mode:
    key = (name or DEFAULT_MODE).strip().lower()
    if key not in MODES:
        raise SystemExit(f"未知模式：{name!r}，可选：{', '.join(MODES)}")
    return MODES[key]


def list_modes() -> List[Dict[str, Any]]:
    return [m.as_dict() for m in MODES.values()]


def render_table() -> str:
    """模式对照表（窄终端也能看）。"""
    head = f"{'模式':<10}{'谁持有会话':<34}{'任务从哪来':<28}{'需要Hub'}"
    rows = [head, "-" * 84]
    for m in MODES.values():
        rows.append(f"{m.name:<10}{m.owner:<34}{m.dispatch:<28}{'是' if m.needs_hub else '否'}")
    return "\n".join(rows)
