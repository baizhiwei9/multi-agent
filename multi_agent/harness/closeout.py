"""统一收尾：一次分析固定产出 closeout.json / closeout.md / 调用图 / 费用图。"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from . import graph as call_graph


def write(ledger: Any, out_dir: str, *, subject: str, run_id: str,
          policy: Any, goal: str = "", as_of: str = "",
          title: Optional[str] = None) -> Dict[str, Any]:
    os.makedirs(out_dir, exist_ok=True)
    data = ledger.to_dict(run_id=run_id, subject=subject, goal=goal,
                          policy=policy, as_of=as_of)
    json_path = os.path.join(out_dir, "closeout.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)

    md_path = os.path.join(out_dir, "closeout.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(_markdown(data, title or f"角色调用台账 · {subject}"))

    graph_path = os.path.join(out_dir, "role_call_graph.png")
    chart_path = os.path.join(out_dir, "role_calls_cost.png")
    warnings: List[str] = []
    try:
        call_graph.render(ledger, graph_path,
                          title=title or f"{subject} · 角色调用关系图")
    except Exception as exc:  # noqa: BLE001 - 图失败不影响台账
        warnings.append(f"graph: {type(exc).__name__}: {exc}")
        graph_path = ""

    try:
        _cost_chart(data, chart_path, subject)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"cost_chart: {type(exc).__name__}: {exc}")
        chart_path = ""

    return {"ok": not warnings, "dir": os.path.abspath(out_dir),
            "json": json_path, "md": md_path,
            "graph": graph_path, "chart": chart_path,
            "summary": data["summary"], "limits": data["limits"],
            "warnings": warnings}


def _markdown(data: Dict[str, Any], title: str) -> str:
    s, lim = data["summary"], data["limits"]
    lines = [f"# {title}", "",
             f"- run: {data['run_id']}；as_of: {data.get('as_of') or '-'}；"
             f"顺序：按调用发生顺序（seq）",
             f"- 调用 {s['total_calls']} 次（重试 {s['retries']}）/ 上限 {lim['max_calls']}；"
             f"总花费 {s['total_cost']:.2f} {lim['currency']}；"
             f"有效 {s['productive_cost']:.2f}；试错 {s['sunk_cost']:.2f}", "",
             "## 预算", "",
             "| 项 | 上限 | 已用 | 剩余 | 是否超 |",
             "|---|---|---|---|---|",
             f"| 调用次数 | {lim['max_calls']} | {lim['used_calls']} | {lim['remaining_calls']} | "
             f"{'是' if lim['calls_exceeded'] else '否'} |",
             f"| 费用（{lim['currency']}） | {lim['max_cost'] if lim['max_cost'] is not None else '未设'} | "
             f"{lim['used_cost']:.2f} | {lim['remaining_cost'] if lim['remaining_cost'] is not None else '-'} | "
             f"{'是' if lim['cost_exceeded'] else '否'} |", "",
             "## 按角色汇总", "",
             "| 角色 | 调用 | 重试 | 成功/降级/失败 | token | 花费 | 其中试错 |",
             "|---|---|---|---|---|---|---|"]
    for r in data["roles"]:
        lines.append(f"| {r['role']} | {r['calls']} | {r['retries']} | "
                     f"{r['ok']}/{r['degraded']}/{r['failed']} | {r['tokens']} | "
                     f"{r['cost']:.2f} | {r['sunk']:.2f} |")
    lines += ["", "## 按调用顺序", "",
              "| seq | 从 | 到 | 动作 | 第几次 | 状态 | 跳转 | 花费 | 类型 | 备注 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for c in data["calls"]:
        lines.append(f"| {c['seq']} | {c['from_role']} | {c['to_role']} | {c['action']} | "
                     f"{c['attempt']} | {c['status']} | {c['transition']} | "
                     f"{float(c['cost'] or 0):.2f} | {c['cost_class']} | {c.get('reason') or ''} |")
    return "\n".join(lines) + "\n"


def _cost_chart(data: Dict[str, Any], path: str, subject: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from ..observability.flow import _font_path

    roles = sorted(data["roles"], key=lambda r: r["cost"])
    if not roles:
        raise ValueError("没有角色数据")
    fp = font_manager.FontProperties(fname=str(_font_path()))
    names = [r["role"] for r in roles]
    calls = [r["calls"] for r in roles]
    cost = [r["cost"] for r in roles]
    sunk = [r["sunk"] for r in roles]

    fig, axes = plt.subplots(1, 2, figsize=(12, max(4.2, 0.42 * len(roles) + 2.2)), dpi=160)
    ax = axes[0]
    ax.barh(names, calls, color="#3b82f6")
    ax.set_title("每个角色被调用次数", fontproperties=fp, fontsize=14)
    ax.set_xlabel("调用次数", fontproperties=fp)
    for i, v in enumerate(calls):
        ax.text(v + 0.05, i, str(v), va="center", fontsize=9)

    ax = axes[1]
    ax.barh(names, [c - s for c, s in zip(cost, sunk)], color="#22c55e", label="有效")
    ax.barh(names, sunk, left=[c - s for c, s in zip(cost, sunk)], color="#f59e0b", label="试错")
    ax.set_title("每个角色花费（%s）" % data["limits"]["currency"], fontproperties=fp, fontsize=14)
    ax.set_xlabel(data["limits"]["currency"], fontproperties=fp)
    ax.legend(prop=fp, fontsize=9)
    for i, v in enumerate(cost):
        ax.text(v + 0.002, i, f"{v:.2f}", va="center", fontsize=9)

    for ax in axes:
        for label in ax.get_yticklabels():
            label.set_fontproperties(fp)
        for label in ax.get_xticklabels():
            label.set_fontsize(8)
    fig.suptitle("%s · 角色调用次数与费用（合计 %.2f 元 / 试错 %.2f 元）"
                 % (subject, data["summary"]["total_cost"], data["summary"]["sunk_cost"]),
                 fontproperties=fp, fontsize=15)
    plt.rcParams["axes.unicode_minus"] = False
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)