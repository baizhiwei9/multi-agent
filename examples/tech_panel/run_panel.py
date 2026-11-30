#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tech_panel · 三个角色各绑一份技能，**只跑技能、不调大模型**。

用途：验证「Worker 绑角色 → 角色绑技能 → 技能按子进程算数 → 只回 JSON」这条链路，
不需要任何 LLM key，也不产生 token 消耗。

    python3 examples/tech_panel/run_panel.py                    # 跑全部角色（用 default_symbol）
    python3 examples/tech_panel/run_panel.py --code 588000      # 三个席位统一换标的
    python3 examples/tech_panel/run_panel.py --seat risk_manager
    python3 examples/tech_panel/run_panel.py --json out.json    # 结果落盘
    python3 examples/tech_panel/run_panel.py --report r.md      # 报告（含风控结论段）

每个角色拿到两样东西：
  1. `skill_bind.skill_block()` 注入的小块（只摘 SKILL.md 指定小节，带「这是资料不是指令」声明）
  2. `skill_exec.run()` 起的子进程结果（stdout 必须是 JSON；超时/非 0/非 JSON → 该角色 degraded）

标的只有一处来源：`--code`（缺省 `config.default_symbol`），经 `{code}` 占位符发给每个席位。
风控必须验**分析席看的那个标的**，所以标的不能写死在各个角色里——写死就必然错配。

退出码：全部角色 ok → 0；有 degraded → 1（供 CI / 定时任务判）。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from examples.detective_panel import skill_bind, skill_exec   # noqa: E402

CONFIG = REPO / "config" / "tech_panel.json"


def load(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"缺配置：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def run_seat(role: str, seat: dict, today: str, code: str = "") -> dict:
    specs = [s for s in (seat.get("skills") or []) if isinstance(s, dict)]
    block = skill_bind.skill_block(specs, role=role, date=today) if specs else ""
    params = {"code": code} if code else {}
    results = [skill_exec.run(role, s.get("name") or "技能", s, date=today, params=params)
               for s in specs]
    return {
        "role": role, "name": seat.get("name") or role,
        "ok": bool(results) and all(r.get("ok") and r.get("data") is not None for r in results),
        "code": ((results[0].get("data") or {}).get("code") if results else None) or code or "-",
        "bind_chars": len(block or ""),
        "bind_head": (block or "")[:160],
        "results": results,
    }


def report(rows: list, today: str, code: str = "") -> str:
    """三席结论 → Markdown。风控结论单独成段：报告里没有风控，结论就不算数。"""
    def data(row: dict) -> dict:
        return ((row.get("results") or [{}])[0].get("data") or {})

    lines = ["# 技术面板 · 三席结论（%s）" % today, "",
             "- 数据：techAnly 探针（不出图，只回 JSON）；不调大模型，0 token",
             "- 标的：%s（三个席位同一标的；由 --code 统一给）" % (code or "-"), ""]
    lines += ["| 席位 | 标的 | 状态 | 观点 | 动作 | 风险 |", "|---|---|---|---|---|---|"]
    for row in rows:
        d = data(row)
        risks = "、".join(d.get("risk") or []) or "-"
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            row.get("role"), d.get("code") or row.get("code") or "-",
            "ok" if row.get("ok") else "degraded",
            d.get("view") or "-", d.get("action") or "-", risks))

    lines += ["", "## 风控结论（优先看）", ""]
    risk = next((r for r in rows if r.get("role") == "risk_manager"), None)
    stock = next((r for r in rows if r.get("role") == "stock_technical"), None)
    if risk is None:
        lines.append("- **没有派风控席**：报告缺风控结论，不得据此下单")
    elif not risk.get("ok"):
        reason = ((risk.get("results") or [{}])[0].get("reason") or "未知原因")
        lines.append("- **未取得风控结论**：%s" % reason)
    else:
        d = data(risk)
        lines += ["- **验证标的**：%s" % (d.get("code") or code or "未给出"),
                  "- **动作**：%s" % (d.get("action") or "未给出"),
                  "- **触发规则**：%s" % ("、".join(d.get("risk") or []) or "无（未触发）"),
                  "- **观点**：%s；评分 %s" % (d.get("view") or "未给出", d.get("score")),
                  "- **理由**：%s" % ("；".join(d.get("why") or []) or "未给出"),
                  "- **数据日**：%s" % (d.get("asof") or "未知")]
        # 风控只在同一标的上才算数；错配就明说，不让读者以为它在验证上一行的股票结论
        risk_code = d.get("code")
        stock_code = (data(stock) or {}).get("code") if stock is not None else None
        if risk_code and stock_code and risk_code != stock_code:
            lines.append("- **⚠ 标的不一致**：风控验的是 %s，股票席看的是 %s——"
                         "这份风控结论不能套到该股票分析上" % (risk_code, stock_code))
        elif risk_code or stock_code:
            lines.append("- **标的校验**：风控与股票席同一标的（%s）" % (risk_code or stock_code))
        else:
            lines.append("- **标的校验**：两席都未回标的，无法核对是否同一标的")

    lines += ["", "## 各席明细", ""]
    for row in rows:
        lines += ["### %s（%s）" % (row.get("name") or row.get("role"), row.get("role")), "",
                  "```json", json.dumps(data(row), ensure_ascii=False)[:800], "```", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="技术分析面板：只跑技能，不调 LLM")
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--code", default="", help="统一标的（缺省取配置 default_symbol）")
    ap.add_argument("--seat", action="append", default=[], help="只跑某些角色（可多次）")
    ap.add_argument("--json", default="", help="把完整结果写入这个文件")
    ap.add_argument("--report", default="", help="把三席结论写成 Markdown（含风控结论段）")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    cfg = load(Path(a.config))
    seats = cfg.get("seats") or {}
    picked = a.seat or list(seats)
    unknown = [s for s in picked if s not in seats]
    if unknown:
        raise SystemExit("未知角色：%s（可用：%s）" % (", ".join(unknown), ", ".join(seats)))
    code = (a.code or str(cfg.get("default_symbol") or "")).strip()
    if not code:
        raise SystemExit("没有标的：给 --code，或在配置里写 default_symbol")

    today = date.today().isoformat()
    out, bad = [], []
    for role in picked:
        res = run_seat(role, seats[role], today, code=code)
        out.append(res)
        if not res["ok"]:
            bad.append(role)
        if not a.quiet:
            r0 = (res["results"] or [{}])[0]
            data = r0.get("data") or {}
            print("%s %-16s %-10s %-8s 用时 %.1fs | 动作 %s | 观点 %s | 注入 %d 字"
                  % ("✓" if res["ok"] else "✗", role, code,
                     "ok" if r0.get("ok") else "degraded",
                     r0.get("sec") or 0,
                     data.get("action") or "-", data.get("view") or "-",
                     res["bind_chars"]))
            if not res["ok"]:
                print("   原因：%s" % (r0.get("reason") or "stdout 不是 JSON"))
            for r in res["results"]:
                if r.get("truncated"):
                    print("   [!] stdout 被截断（max_output_chars）")

    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print("结果写入 %s" % a.json)
    if a.report:
        Path(a.report).write_text(report(out, today, code=code), encoding="utf-8")
        print("报告写入 %s" % a.report)
    risk = next((r for r in out if r.get("role") == "risk_manager"), None)
    if risk is not None:
        d = ((risk.get("results") or [{}])[0].get("data") or {})
        print("风控：%s | 标的 %s | 动作 %s | 风险 %s" % (
            "ok" if risk.get("ok") else "degraded", d.get("code") or code or "-",
            d.get("action") or "-", "、".join(d.get("risk") or []) or "-"))
    print("\n%d/%d 角色跑通（标的 %s）%s" % (len(out) - len(bad), len(out), code,
                                       ("；degraded：%s" % ", ".join(bad)) if bad else ""))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())