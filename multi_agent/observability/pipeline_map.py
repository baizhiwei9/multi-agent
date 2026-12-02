"""调用框架图：把一次流水线运行画成「谁调用了谁」的 DAG。

为什么要这张图
-------------
报告回答「结论是什么」，日志回答「哪里没做好」，但两者都看不出这次到底按什么
顺序、经过哪些角色。日志官在 Reporter 之前接一次，顺手把 Coordinator 注入的
步骤表画成 DAG：节点 = 步骤（capability/action），边 = depends_on，
颜色 = 该步真实终态（成功 / 降级 / 跳过 / 失败）。三件产物因此一一对应：

    release_report.md   报告（Reporter）
    pipeline_map.png    调用框架图（本模块）
    logger_log.md       日志（Logger）

零 token、纯本地；Pillow 缺失时明确返回 `ok=False`，不假装画过。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

try:                                    # 画图是可选能力：没装 Pillow 不影响流水线
    from PIL import Image, ImageDraw, ImageFont
except ImportError:                     # pragma: no cover
    Image = ImageDraw = ImageFont = None  # type: ignore

from .flow import _font_path

#: 画布与节点尺寸
_MARGIN = 40
_HEADER = 118
_FOOTER = 62
_NODE_W = 268
_NODE_H = 58
_VGAP = 34
_HGAP = 30

#: 终态配色：填充 / 描边 / 文字
_STATE_STYLE = {
    "succeeded": ("#dcfce7", "#16a34a", "#14532d"),
    "degraded": ("#fef3c7", "#d97706", "#78350f"),
    "failed": ("#fee2e2", "#dc2626", "#7f1d1d"),
    "skipped": ("#f1f5f9", "#94a3b8", "#475569"),
    "running": ("#dbeafe", "#2563eb", "#1e3a8a"),
    "pending": ("#ffffff", "#cbd5e1", "#64748b"),
}
_STATE_LABEL = {"succeeded": "成功", "degraded": "降级", "failed": "失败",
                "skipped": "跳过", "running": "运行中", "pending": "待跑"}
_LOGGER_ACCENT = "#7c3aed"


def _font(size: int):
    return ImageFont.truetype(str(_font_path()), size)


def _fit(draw, text: str, font, width: int) -> str:
    """按像素宽度截断并加省略号。"""
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…" if text else ""


def _levels(nodes: List[Dict[str, Any]], names: Dict[str, int]) -> Dict[str, int]:
    """按 depends_on 求最长路径层级；环或缺失依赖当根处理，不抛错。"""
    deps = {n["name"]: [d for d in (n.get("depends_on") or []) if d in names] for n in nodes}
    level: Dict[str, int] = {}

    def depth(name: str, seen: Tuple[str, ...] = ()) -> int:
        if name in level:
            return level[name]
        if name in seen:
            return 0
        parents = deps.get(name) or []
        value = 0 if not parents else 1 + max(depth(p, seen + (name,)) for p in parents)
        level[name] = value
        return value

    for n in nodes:
        depth(n["name"])
    return level


def build_graph(run: Dict[str, Any]) -> Dict[str, Any]:
    """把运行快照整理成节点/边/层级（可单独测试，不依赖 Pillow）。"""
    raw = run.get("steps") or []
    nodes: List[Dict[str, Any]] = []
    seen = set()
    for step in raw:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        err = step.get("error") or {}
        nodes.append({
            "name": name,
            "capability": str(step.get("capability") or ""),
            "action": str(step.get("action") or ""),
            "state": str(step.get("state") or "pending"),
            "degraded": bool(step.get("degraded")),
            "depends_on": [str(d) for d in (step.get("depends_on") or []) if str(d) in seen or True],
            "message": str((err.get("message") if isinstance(err, dict) else err) or ""),
        })
    names = {n["name"]: i for i, n in enumerate(nodes)}
    level = _levels(nodes, names)
    for n in nodes:
        n["level"] = level.get(n["name"], 0)
        n["depends_on"] = [d for d in n["depends_on"] if d in names]
    edges = [{"from": d, "to": n["name"]} for n in nodes for d in n["depends_on"]]
    return {"nodes": nodes, "edges": edges,
            "levels": max((n["level"] for n in nodes), default=0) + 1}


def render_run(run: Dict[str, Any], out_path: str, title: Optional[str] = None,
               logger_summary: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """画 PNG；返回 {ok, path, nodes, edges, reason}。"""
    if Image is None:
        return {"ok": False, "reason": "未安装 Pillow，跳过调用框架图"}
    graph = build_graph(run)
    nodes = graph["nodes"]
    if not nodes:
        return {"ok": False, "reason": "运行快照里没有步骤，无法画图"}

    by_level: Dict[int, List[Dict[str, Any]]] = {}
    for n in nodes:
        by_level.setdefault(n["level"], []).append(n)
    cols = max(len(v) for v in by_level.values())
    width = _MARGIN * 2 + cols * _NODE_W + max(0, cols - 1) * _HGAP
    height = _HEADER + graph["levels"] * _NODE_H + max(0, graph["levels"] - 1) * _VGAP + _FOOTER

    image = Image.new("RGB", (width, height), "#ffffff")
    draw = ImageDraw.Draw(image)
    f_title = _font(28)
    f_sub = _font(14)
    f_node = _font(19)
    f_meta = _font(13)
    f_state = _font(12)

    head = title or f"调用框架图 · {run.get('pipeline') or ''}"
    draw.text((_MARGIN, 26), head, font=f_title, fill="#0f172a")
    run_id = str(run.get("run_id") or "")
    sub = f"运行 {run_id} · 生成 {datetime.now().strftime('%Y-%m-%d %H:%M')} · " \
          f"步骤 {len(nodes)} · 边 {len(graph['edges'])}"
    draw.text((_MARGIN, 64), sub, font=f_sub, fill="#475569")

    # 图例
    x = _MARGIN
    for state in ("succeeded", "degraded", "skipped", "failed", "pending"):
        fill, line, _ = _STATE_STYLE[state]
        y = 90
        draw.rounded_rectangle([x, y, x + 14, y + 14], radius=3, fill=fill, outline=line)
        label = _STATE_LABEL[state]
        draw.text((x + 19, y - 1), label, font=f_state, fill="#475569")
        x += 19 + int(draw.textlength(label, font=f_state)) + 18
    draw.text((x, 89), "紫框 = 日志官", font=f_state, fill=_LOGGER_ACCENT)

    # 节点坐标：每层居中
    pos: Dict[str, Tuple[int, int]] = {}
    for lvl, row in by_level.items():
        row_w = len(row) * _NODE_W + max(0, len(row) - 1) * _HGAP
        left = (_MARGIN + (_MARGIN + cols * _NODE_W + max(0, cols - 1) * _HGAP - _MARGIN) / 2
                - row_w / 2)
        top = _HEADER + lvl * (_NODE_H + _VGAP)
        for i, n in enumerate(row):
            pos[n["name"]] = (int(left + i * (_NODE_W + _HGAP)), int(top))

    # 先画边，再画节点，避免线压字
    for edge in graph["edges"]:
        a, b = pos.get(edge["from"]), pos.get(edge["to"])
        if not a or not b:
            continue
        x1, y1 = a[0] + _NODE_W // 2, a[1] + _NODE_H
        x2, y2 = b[0] + _NODE_W // 2, b[1]
        mid = y1 + _VGAP // 2
        draw.line([(x1, y1), (x1, mid)], fill="#94a3b8", width=2)
        draw.line([(x1, mid), (x2, mid)], fill="#94a3b8", width=2)
        draw.line([(x2, mid), (x2, y2 - 2)], fill="#94a3b8", width=2)
        draw.polygon([(x2 - 5, y2 - 8), (x2 + 5, y2 - 8), (x2, y2 - 1)], fill="#64748b")

    for n in nodes:
        x0, y0 = pos[n["name"]]
        state = n["state"]
        fill, line, ink = _STATE_STYLE.get(state, _STATE_STYLE["pending"])
        is_logger = n["capability"] == "logger"
        draw.rounded_rectangle([x0, y0, x0 + _NODE_W, y0 + _NODE_H], radius=9,
                               fill=fill, outline=_LOGGER_ACCENT if is_logger else line,
                               width=3 if is_logger else 2)
        draw.text((x0 + 12, y0 + 7), _fit(draw, n["name"], f_node, _NODE_W - 78),
                  font=f_node, fill="#0f172a")
        meta = f"{n['capability']}/{n['action']}".strip("/") or "—"
        draw.text((x0 + 12, y0 + 34), _fit(draw, meta, f_meta, _NODE_W - 24),
                  font=f_meta, fill="#475569")
        label = _STATE_LABEL.get(state, state)
        lw = int(draw.textlength(label, font=f_state))
        draw.text((x0 + _NODE_W - 12 - lw, y0 + 8), label, font=f_state, fill=ink)

    # 页脚：把日志官的统计一起带上，三件产物互相指路
    if logger_summary:
        text = (f"日志官：新增 {logger_summary.get('new', 0)} · "
                f"复发 {logger_summary.get('reopened', 0)} · "
                f"已补齐 {logger_summary.get('closed', 0)} · "
                f"仍未解决 {logger_summary.get('open', 0)}"
                f"　→ 明细见 logger_log.md")
        draw.text((_MARGIN, height - _FOOTER + 20), text, font=f_sub, fill="#334155")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    image.save(out_path)
    meta_path = os.path.splitext(out_path)[0] + ".json"
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump({"run_id": run.get("run_id"), "pipeline": run.get("pipeline"),
                   "generated": datetime.now().isoformat(timespec="seconds"),
                   **graph}, fh, ensure_ascii=False, indent=1)
    return {"ok": True, "path": out_path, "meta": meta_path,
            "nodes": len(nodes), "edges": len(graph["edges"]),
            "levels": graph["levels"]}


def refresh_manifest(out_dir: str) -> Dict[str, Any]:
    """重算 manifest.json / checksums.sha256 里的文件哈希。

    为什么需要：调用框架图在 run 结束时会被**重画一次**（日志官出的是中途快照），
    早先算好的 sha256 立刻过期。这里不重算业务数据，只把已有清单里变过的文件
    重新取字节数与哈希，保证 `sha256sum -c` 仍然通过。
    """
    manifest_path = os.path.join(out_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return {"ok": False, "reason": "没有 manifest，跳过"}
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return {"ok": False, "reason": f"manifest 不可读：{exc}"}
    entries = data.get("files") or []
    changed = 0
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        path = os.path.join(out_dir, str(entry["path"]))
        if not os.path.isfile(path):
            continue
        size = os.path.getsize(path)
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        digest = h.hexdigest()
        if entry.get("bytes") != size or entry.get("sha256") != digest:
            entry["bytes"] = size
            entry["sha256"] = digest
            changed += 1
    data["count"] = len(entries)
    data["total_bytes"] = sum(int(e.get("bytes") or 0) for e in entries if isinstance(e, dict))
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    checksums = os.path.join(out_dir, "checksums.sha256")
    if os.path.isfile(checksums):
        with open(checksums, "w", encoding="utf-8") as fh:
            for e in entries:
                if isinstance(e, dict) and e.get("sha256"):
                    fh.write(f"{e['sha256']}  {e['path']}\n")
    return {"ok": True, "changed": changed, "files": len(entries)}