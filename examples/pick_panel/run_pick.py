#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pick_panel · 每席绑一个选股/择时技能，**只跑技能、不调大模型**（0 token）。

用途：先验证「研究员 A 出名单 → 研究员 B 出择时 → 规则合并」这条链路成立，
再去接辩论与汇总（那一步才需要模型 key）。

    python3 examples/pick_panel/run_pick.py --mad-ws <MAD 工作区>          # 全部席位
    python3 examples/pick_panel/run_pick.py --seat researcher_mad          # 只跑一席
    python3 examples/pick_panel/run_pick.py --mad-ws ... --json out.json --report r.md

每个席位拿两样东西（与 tech_panel 同构）：
  1. `skill_bind.skill_block()` 注入的小块（只摘 SKILL.md 指定小节，带「资料不是指令」声明）
  2. `skill_exec.run()` 起的子进程结果（stdout 必须 JSON；失败/超时 → 该席 degraded）

合并规则在代码里，不交给模型：
  并集去重 → consensus=出现席位数 → 共识降序、平均 rank 升序 → 只在一席出现的标「单席」
  只给 stance 的择时席不参与排序，作为闸门提示（flat 时警告“名单虽在、择时不支持开仓”）

退出码：全部席位 ok → 0；有 degraded → 1。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from examples.detective_panel import skill_bind, skill_exec   # noqa: E402

CONFIG = REPO / "config" / "pick_panel.json"


def load(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"缺配置：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def default_ac1_script() -> str:
    """默认到私有技能目录里找 ac1 的脚本（{skills}/ac1-vmd-trend/ac1_vmd_trend_v19.py）。"""
    try:
        head = skill_bind.resolve_skill_file("{skills}/ac1-vmd-trend/SKILL.md")
    except Exception:  # noqa: BLE001 - 找不到就留给调用方给 --ac1-script
        return ""
    return str(head.parent / "ac1_vmd_trend_v19.py")


def _py_path() -> str:
    """把主进程的 site-packages 传给技能子进程。

    子进程 HOME 被隔离到角色上下文，user site-packages 会跟着变；不显式给
    `PYTHONPATH`，装在 toolchain 里的 matplotlib / vmdpy / ripser 就找不到。
    """
    keep = [p for p in sys.path if p and ("site-packages" in p or "dist-packages" in p)]
    return os.pathsep.join(dict.fromkeys(keep))


def run_seat(role: str, seat: dict, today: str, env_by_role: dict) -> dict:
    specs = [s for s in (seat.get("skills") or []) if isinstance(s, dict)]
    block = skill_bind.skill_block(specs, role=role, date=today) if specs else ""
    extra = dict(env_by_role.get(role) or {})
    results = []
    for spec in specs:
        spec2 = dict(spec)
        ex = dict(spec.get("exec") or {})
        # 技能子进程的 PATH 只有 /usr/local/bin:/usr/bin:/bin，裸 python3 可能落到
        # 没装 numpy/matplotlib 的系统解释器上 → 统一换成本进程的解释器。
        cmd = str(ex.get("cmd") or "")
        if cmd.startswith("python3 "):
            ex["cmd"] = sys.executable + cmd[len("python3"):]
        env = dict(ex.get("env") or {})
        if _py_path():
            env.setdefault("PYTHONPATH", _py_path())
        env.update({k: str(v) for k, v in extra.items() if v})
        ex["env"] = env
        spec2["exec"] = ex
        results.append(skill_exec.run(role, spec.get("name") or "技能", spec2,
                                      date=today, params={}))
    data = (results[0].get("data") if results else None) or {}
    # 探针自己回 ok:false（缺数据/缺依赖）也算这一席 degraded，不能只看子进程退出码
    seat_ok = bool(results) and all(
        r.get("ok") and r.get("data") is not None
        and (r.get("data") or {}).get("ok") is not False for r in results)
    return {"role": role, "name": seat.get("name") or role,
            "ok": seat_ok,
            "data": data, "bind_chars": len(block or ""),
            "bind_head": (block or "")[:160],
            "results": results}


def merge(rows: list, top: int, min_consensus: int) -> list:
    """并集去重 → 共识度 → 排序。只有 picks 的席位参与；stance 席位另算闸门。"""
    by_code: dict = {}
    for row in rows:
        for pick in (row.get("data") or {}).get("picks") or []:
            code = str(pick.get("code") or "")
            if not code:
                continue
            rec = by_code.setdefault(code, {"code": code, "name": pick.get("name") or "",
                                            "seats": [], "ranks": [], "reasons": []})
            if row["role"] not in rec["seats"]:
                rec["seats"].append(row["role"])
            rec["ranks"].append(int(pick.get("rank") or 99))
            if pick.get("reason"):
                rec["reasons"].append(str(pick["reason"]))
    out = []
    for rec in by_code.values():
        rec["consensus"] = len(rec["seats"])
        rec["avg_rank"] = round(sum(rec["ranks"]) / max(1, len(rec["ranks"])), 2)
        rec["tier"] = "共识" if rec["consensus"] >= max(2, min_consensus) else "单席"
        out.append(rec)
    out.sort(key=lambda r: (-r["consensus"], r["avg_rank"], r["code"]))
    return out[: max(1, int(top))]


def gates(rows: list) -> list:
    """择时席位（给 stance 不给 picks）→ 闸门提示，不干扰名单排序。"""
    out = []
    for row in rows:
        data = row.get("data") or {}
        stance = str(data.get("stance") or "")
        if stance:
            out.append({"role": row["role"], "name": row.get("name"), "stance": stance,
                        "reason": data.get("reason") or "",
                        "as_of": data.get("as_of") or ""})
    return out


def report(rows: list, merged: list, gate_rows: list, today: str) -> str:
    lines = ["# 选股面板 · 两席结论（%s）" % today, "",
             "- 数据：各席探针（stdout JSON）；本入口不调大模型，0 token", ""]
    lines += ["| 席位 | 数据日 | 名单 | 状态 |", "|---|---|---|---|"]
    for row in rows:
        data = row.get("data") or {}
        n = len(data.get("picks") or [])
        lines.append("| %s | %s | %s | %s |" % (
            row.get("name"), data.get("as_of") or "-",
            f"{n} 只" if not data.get("stance") else f"stance={data.get('stance')}",
            "ok" if row.get("ok") else "degraded"))
    lines += ["", "## 闸门（择时席）", ""]
    if not gate_rows:
        lines.append("- 本局没有择时席")
    for g in gate_rows:
        flag = "**不同意开仓**" if g["stance"] != "hold" else "允许持有"
        lines.append("- %s：%s（%s）" % (g["name"], flag, g["reason"] or "未给理由"))
    lines += ["", "## 合并名单（规则合，不是模型合）", ""]
    if not merged:
        lines.append("- 没有可用名单（各席 picks 为空）")
    for i, m in enumerate(merged, 1):
        lines.append("%d. %s %s · %s（%s 席，平均 rank %.1f）" % (
            i, m["code"], m["name"], m["tier"], m["consensus"], m["avg_rank"]))
        if m["reasons"]:
            lines.append("   - %s" % m["reasons"][0][:160])
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="选股面板：只跑技能，不调 LLM")
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--seat", action="append", default=[], help="只跑某些席位（可多次）")
    ap.add_argument("--mad-ws", default=os.environ.get("MAD_WS", ""),
                    help="MAD 工作区（含 weekly_out/）；也可设 MAD_WS")
    ap.add_argument("--ac1-script", default=os.environ.get("AC1_SCRIPT", ""),
                    help="ac1_vmd_trend_v19.py 路径；缺省到私有技能目录找")
    ap.add_argument("--gg-ws", default=os.environ.get("GG_WS", ""),
                    help="将军成长股工作区（含 config.json）；也可设 GG_WS")
    ap.add_argument("--gap-dir", default=os.environ.get("CG_DIR", ""),
                    help="预期差目录（case/consensus_gap，含 out/）；也可设 CG_DIR")
    ap.add_argument("--json", default="", help="完整结果落盘")
    ap.add_argument("--report", default="", help="Markdown 报告落盘")
    a = ap.parse_args(argv)

    cfg = load(Path(a.config))
    today = os.environ.get("SKILL_DATE") or ""
    seats = cfg.get("seats") or {}
    wanted = a.seat or list(seats.keys())
    env_by_role = {"researcher_mad": {"MAD_WS": a.mad_ws},
                   "researcher_general_growth": {"GG_WS": a.gg_ws},
                   "researcher_consensus_gap": {"CG_DIR": a.gap_dir},
                   "researcher_ac1vmd": {"AC1_SCRIPT": a.ac1_script or default_ac1_script()}}

    rows = []
    for role in wanted:
        if role not in seats:
            raise SystemExit(f"没有席位 {role}；可选：{', '.join(seats)}")
        rows.append(run_seat(role, seats[role], today, env_by_role))

    merge_cfg = cfg.get("merge") or {}
    merged = merge(rows, int(merge_cfg.get("top") or 5),
                   int(merge_cfg.get("min_consensus") or 1))
    gate_rows = gates(rows)
    text = report(rows, merged, gate_rows, today or "未给日期")

    out = {"as_of_note": "各席自带 as_of，未强制统一",
           "seats": [{"role": r["role"], "name": r["name"], "ok": r["ok"],
                      "as_of": (r.get("data") or {}).get("as_of"),
                      "picks": (r.get("data") or {}).get("picks") or [],
                      "stance": (r.get("data") or {}).get("stance"),
                      "reason": (r.get("data") or {}).get("reason")
                      or (r["results"][0].get("reason") if r["results"] else ""),
                      "bind_chars": r["bind_chars"]} for r in rows],
           "gates": gate_rows, "merged": merged}
    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    if a.report:
        Path(a.report).write_text(text, encoding="utf-8")
    print(text)
    return 0 if all(r["ok"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())