"""程序化绘制架构图（不用任何生图模型）。

产出两张 PNG：

    python scripts/draw_architecture.py
    -> docs/assets/architecture-framework.png     框架 / 项目 / 部署形态
    -> docs/assets/architecture-dsh-flow.png      DSH 多 Agent 经 MCP 协调者的编排流程

大模型只负责判断、对话、分析总结；流程与框线全部由代码画，改图改代码即可复现。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "assets"

FONT_CANDIDATES = (
    os.environ.get("PANEL_CHART_FONT") or "",
    "/home/work/dumate/5eaa88f7d2d5403f9ae855f5fcfd7f34/workspace/.fonts/NotoSansSC-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf",
)

INK = (33, 37, 41)
MUTED = (90, 98, 106)
LINE = (120, 128, 136)
BLUE = (232, 241, 252)
BLUE_LINE = (86, 128, 190)
GREEN = (234, 246, 236)
GREEN_LINE = (72, 148, 96)
AMBER = (255, 246, 226)
AMBER_LINE = (198, 152, 58)
GREY = (244, 245, 247)
WHITE = (255, 255, 255)


def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size)
    raise SystemExit("找不到中文字体：设置 PANEL_CHART_FONT 指向 .ttf/.ttc")


def _text(draw: ImageDraw.ImageDraw, xy: Tuple[int, int], body: str, size: int = 20,
          fill=INK, anchor: str = "la") -> None:
    draw.multiline_text(xy, body, font=_font(size), fill=fill, anchor=anchor,
                        spacing=6)


def _box(draw: ImageDraw.ImageDraw, box: Sequence[int], title: str,
         lines: Iterable[str] = (), fill=BLUE, edge=BLUE_LINE, title_size=22,
         body_size=18, radius: int = 14) -> Tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=edge, width=2)
    _text(draw, (x0 + 18, y0 + 14), title, title_size, INK)
    offset = y0 + 50
    for line in lines:
        _text(draw, (x0 + 18, offset), line, body_size, MUTED)
        offset += 26
    return (x0, y0, x1, y1)


def _arrow(draw: ImageDraw.ImageDraw, start: Tuple[int, int], end: Tuple[int, int],
           label: str = "", color=LINE, width: int = 2, size: int = 16,
           label_offset: Tuple[int, int] = (0, -16)) -> None:
    draw.line([start, end], fill=color, width=width)
    x, y = end
    sx, sy = start
    if abs(x - sx) >= abs(y - sy):          # 水平为主
        sign = 1 if x >= sx else -1
        pts = [(x, y), (x - 12 * sign, y - 6), (x - 12 * sign, y + 6)]
    else:
        sign = 1 if y >= sy else -1
        pts = [(x, y), (x - 6, y - 12 * sign), (x + 6, y - 12 * sign)]
    draw.polygon(pts, fill=color)
    if label:
        mx = (sx + x) // 2 + label_offset[0]
        my = (sy + y) // 2 + label_offset[1]
        _text(draw, (mx, my), label, size, MUTED, anchor="mm")


def draw_framework(path: Path) -> None:
    img = Image.new("RGB", (1680, 1120), WHITE)
    d = ImageDraw.Draw(img)
    _text(d, (64, 40), "multi-agent 框架 / 项目 / 部署形态（程序绘制）", 30, INK)

    # 框架层
    _text(d, (64, 108), "① 框架（只提供机制，不含任何行情观点）", 22, INK)
    frame = (64, 140, 1616, 400)
    d.rounded_rectangle(frame, radius=18, fill=GREY, outline=(170, 176, 182), width=2)
    boxes = [
        ("Project / RoleSpec", ["声明角色与动作", "handlers() 给实现"], BLUE, BLUE_LINE),
        ("HubServer", ["注册、调度、任务状态", "SQLite 存任务与事件"], BLUE, BLUE_LINE),
        ("AgentRuntime（worker）", ["领任务、执行 handler", "一个进程可绑多个角色"], BLUE, BLUE_LINE),
        ("MCPServer", ["capability__action → tool", "stdio 或 HTTP"], GREEN, GREEN_LINE),
        ("RoleBroker（协调者）", ["roster / claim / speak", "角色占用不抢席位"], AMBER, AMBER_LINE),
        ("TaskStore", ["queued→assigned→done", "幂等 + 审计轨迹"], BLUE, BLUE_LINE),
    ]
    w, gap = 240, 16
    for i, (title, lines, fill, edge) in enumerate(boxes):
        x = 84 + i * (w + gap)
        _box(d, (x, 176, x + w, 356), title, lines, fill, edge, title_size=19, body_size=15)
    _text(d, (84, 372), "策略、取数、提示词、报告排版都在「项目」里；框架只管调度与协议。", 18, MUTED)

    # 项目层
    _text(d, (64, 440), "② 项目（继承框架，各自声明角色）", 22, INK)
    _box(d, (64, 476, 820, 700), "股票交易项目（detective_panel / trade agent）", [
        "角色：4 位行业分析师 · 正反辩手 · 质询方 · 经理 · 审计/风控",
        "流程：新闻 triage → 各席 brief → 辩论 → 经理汇总 → 风控复核",
        "配置：config/detective_panel.json（analysts / rounds / kb）",
        "复用框架：Hub 调度、三档模型、圆桌台账、报告骨架",
    ], BLUE, BLUE_LINE)
    _box(d, (860, 476, 1616, 700), "债券交易项目（bond_panel）", [
        "角色：宏观交易员 · 技术交易员（只看 MA40/MA160）· 风控闸门",
        "流程：新闻 → 两席观点 → 互相质询 → 经理（方向+仓位）→ 风控压规则",
        "配置：config/bond_panel.json（seats / risk / triage）",
        "同一套框架代码，不复制：新建项目只要声明 RoleSpec + handler",
    ], GREEN, GREEN_LINE)

    _arrow(d, (440, 476), (440, 404), "继承 Project", BLUE_LINE)
    _arrow(d, (1238, 476), (1238, 404), "继承 Project", GREEN_LINE)

    # 部署形态
    _text(d, (64, 742), "③ 部署形态（同一套项目，三种跑法）", 22, INK)
    _box(d, (64, 778, 570, 1040), "单进程直跑", [
        "python examples/detective_panel/run_topic.py \"一句话\"",
        "不起服务：进程内直跑，出一份报告",
        "适合：一次性议题、手机端、没有终端",
    ], GREY, (170, 176, 182))
    _box(d, (600, 778, 1106, 1040), "常驻 panel（我之前说的那个）", [
        "一个 Hub 进程 + N 个 worker 进程常驻",
        "角色预先注册，随时接受提交；突发多个议题不用重启",
        "适合：反复调用、多议题并发、要观测任务轨迹",
    ], AMBER, AMBER_LINE)
    _box(d, (1136, 778, 1616, 1040), "MCP 接入（DSH）", [
        "mcp-server 暴露 tool；两种接法：",
        "· --role：启动时写死一个角色（简单）",
        "· --coordinator：panel__claim 自己领角色（推荐）",
    ], GREEN, GREEN_LINE)

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    print(f"已生成 {path}")


def draw_dsh_flow(path: Path) -> None:
    img = Image.new("RGB", (1680, 1080), WHITE)
    d = ImageDraw.Draw(img)
    _text(d, (64, 40), "DSH 多 Agent × MCP 协调者：一次圆桌讨论的流程（程序绘制）", 30, INK)

    _box(d, (64, 120, 470, 520), "DeepSeek Harness", [
        "编排层：只管起几个 sub agent",
        "每个 sub agent 各起一个 MCP 客户端",
        "",
        "sub agent 1   ──┐",
        "sub agent 2   ──┤  各自连同一个协调者",
        "sub agent 3   ──┘",
        "",
        "Harness 不需要知道谁是正方、谁是经理",
    ], BLUE, BLUE_LINE)

    _box(d, (600, 120, 1100, 520), "multi-agent · MCP server（协调者）", [
        "panel__roster   有哪些角色、谁被领了",
        "panel__claim    领角色（可指定/自动分配）",
        "panel__speak    用领到的角色发言",
        "panel__read     读圆桌（增量）",
        "panel__state    谁说过、还差谁",
        "panel__release  释放角色",
    ], AMBER, AMBER_LINE)

    _box(d, (1230, 120, 1616, 520), "Hub + workers", [
        "Hub：注册 / 调度 / 任务状态",
        "worker：执行角色 handler",
        "",
        "bull_policy · bear_valuation",
        "supervisor · risk_manager",
        "（模型调用都在这里发生）",
    ], GREEN, GREEN_LINE)

    _box(d, (600, 620, 1100, 840), "圆桌台账（SQLite，多进程共享）", [
        "claim：role → owner（谁领了哪个席位）",
        "speech：topic → seq / role / text（按序号增量读）",
        "协调者不生成观点，只负责「用谁的身份、发到哪张桌子」",
    ], GREY, (170, 176, 182))

    _box(d, (1230, 620, 1616, 840), "产物", [
        "报告：结论 / 证据充分性 / 各席发言",
        "机器可读：state.json + 任务轨迹",
        "成本：按三档模型分别计价",
    ], BLUE, BLUE_LINE)

    _arrow(d, (470, 240), (600, 240), "1 roster", BLUE_LINE)
    _arrow(d, (470, 300), (600, 300), "2 claim", BLUE_LINE)
    _arrow(d, (470, 360), (600, 360), "3 speak", BLUE_LINE)
    _arrow(d, (1100, 300), (1230, 300), "4 提交任务", AMBER_LINE)
    _arrow(d, (1230, 380), (1100, 380), "5 返回发言", GREEN_LINE)
    _arrow(d, (820, 520), (820, 620), "6 写台账", AMBER_LINE)
    _arrow(d, (980, 620), (980, 520), "7 读前文（增量）", BLUE_LINE)

    _text(d, (64, 900), (
        "要点：① 角色分配由协调者仲裁，不是每个 sub agent 自己写死在配置里；\n"
        "　　　② 发言仍由 Hub 上的 worker 执行——协调者不持有模型 Key，也不编观点；\n"
        "　　　③ 圆桌按 topic + seq 增量读，谁说过、还差谁一目了然，可复现。"
    ), 19, MUTED)

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    print(f"已生成 {path}")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    draw_framework(OUT / "architecture-framework.png")
    draw_dsh_flow(OUT / "architecture-dsh-flow.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())