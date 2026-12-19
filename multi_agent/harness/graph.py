"""把调用账本画成图：节点带「调用次数 / 费用」，跳转与重试各用一种边。"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    Image = ImageDraw = ImageFont = None  # type: ignore

COLORS = {
    "ok": ("#ecfdf5", "#16a34a"),
    "running": ("#f8fafc", "#64748b"),
    "degraded": ("#fffbeb", "#d97706"),
    "failed": ("#fef2f2", "#dc2626"),
    "skipped": ("#f1f5f9", "#94a3b8"),
    "abandoned": ("#f5f3ff", "#7c3aed"),
}


def _font(size: int):
    from ..observability.flow import _font_path
    return ImageFont.truetype(str(_font_path()), size)


def _layout(events: List[Any]) -> Tuple[Dict[str, int], List[List[Any]]]:
    """按 parent_call_id 算深度；同层按 seq 排。返回 depth 与分层节点。"""
    depth: Dict[int, int] = {}
    by_seq = {ev.seq: ev for ev in events}
    last_by_call: Dict[str, Any] = {}
    for ev in events:
        parent = last_by_call.get(ev.parent_call_id or "")
        d = (depth.get(parent.seq, -1) + 1) if parent is not None else 0
        depth[ev.seq] = d
        last_by_call[ev.call_id] = ev
    max_d = max(depth.values() or [0])
    levels: List[List[Any]] = [[] for _ in range(max_d + 1)]
    for ev in events:
        levels[depth[ev.seq]].append(ev)
    return depth, levels


def render(ledger: Any, path: str, *, title: str = "角色调用关系图") -> str:
    if Image is None:
        raise RuntimeError("需要 Pillow 才能画图：pip install pillow")
    events = list(ledger.events)
    if not events:
        raise ValueError("账本为空，画不出调用图")
    depth, levels = _layout(events)
    max_d = len(levels) - 1
    max_n = max(len(x) for x in levels)
    W = max(1100, 300 + 250 * (max_d + 1))
    H = max(620, 150 + 96 * max_n)
    img = Image.new("RGB", (W, H), "#ffffff")
    d = ImageDraw.Draw(img)
    f_title, f_sub = _font(26), _font(13)
    f_name, f_meta = _font(15), _font(11)

    d.text((28, 18), title, font=f_title, fill="#0f172a")
    total = sum(float(ev.cost or 0) for ev in events)
    d.text((30, 54), "按调用发生顺序（seq）展开；共 %d 次调用 / %.2f 元；虚线=跳转，实线=调用"
           % (len(events), total), font=f_sub, fill="#64748b")

    box_w, box_h = 205, 64
    positions: Dict[int, Tuple[int, int]] = {}
    for dep, nodes in enumerate(levels):
        for i, ev in enumerate(nodes):
            x = 30 + dep * 240
            y = 92 + i * 92
            positions[ev.seq] = (x, y)
            fill, border = COLORS.get(ev.status, COLORS["running"])
            d.rounded_rectangle([x, y, x + box_w, y + box_h], radius=9,
                                fill=fill, outline=border, width=2)
            d.text((x + 10, y + 7), ev.to_role[:26], font=f_name, fill="#0f172a")
            d.text((x + 10, y + 29), "%s ×%d" % (ev.action, ev.attempt), font=f_meta, fill="#475569")
            d.text((x + 10, y + 45), "¥%.2f · %s" % (float(ev.cost or 0), ev.status),
                   font=f_meta, fill=border)

    # 先画边，再画节点，避免箭头被节点盖住
    last_by_call: Dict[str, Any] = {}
    for ev in events:
        parent = last_by_call.get(ev.parent_call_id or "")
        if parent is not None:
            x1, y1 = positions[parent.seq]
            x2, y2 = positions[ev.seq]
            sx, sy = x1 + box_w // 2, y1 + box_h
            tx, ty = x2 + box_w // 2, y2
            if ev.transition == "switch":
                _dashed(d, (sx, sy), (tx, ty), fill="#7c3aed")
            else:
                d.line([sx, sy, tx, ty], fill="#94a3b8", width=2)
            d.polygon([(tx, ty), (tx - 4, ty - 8), (tx + 4, ty - 8)], fill="#94a3b8")
        last_by_call[ev.call_id] = ev

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    img.save(path)
    return path


def _dashed(d: Any, a: Tuple[int, int], b: Tuple[int, int], *,
            fill: str = "#7c3aed", dash: int = 7) -> None:
    x1, y1 = a
    x2, y2 = b
    length = max(1, int(((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5))
    for i in range(0, length, dash * 2):
        t1 = i / length
        t2 = min(1.0, (i + dash) / length)
        d.line([x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1,
                x1 + (x2 - x1) * t2, y1 + (y2 - y1) * t2], fill=fill, width=2)