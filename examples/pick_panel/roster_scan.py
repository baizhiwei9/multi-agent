#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""名册自检：把 `config/pick_algos.json` 扫一遍，逐个跑探针，输出「谁可跑、谁缺件」。

    python3 examples/pick_panel/roster_scan.py \
        --precious <precious-task 仓> --dashboard <stock-dashboard 仓> \
        --mad-ws <MAD 工作区> --gg-ws <将军工作区> --cg-dir <case/consensus_gap> \
        --json /tmp/roster.json

判读口径：
  ok=True     探针拿到名单
  ok=False    探针跑通但没数据（缺文件 / 算法没跑过）→ 名册里标「缺件」并给缺的路径
  skipped     名册标 out_of_scope，或本机没有该算法需要的路径（未跑探针）

输出：Markdown 表 + `--json` 的结构化结果；退出码恒为 0（自检不是 CI 门）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def run(cmd: str, timeout: int = 120) -> dict:
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8", TZ="Asia/Shanghai"))
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "探针超时（>%ds）" % timeout}
    out = (proc.stdout or "").strip()
    if not out:
        return {"ok": False, "reason": "无输出；stderr：%s" % (proc.stderr or "")[-200:]}
    try:
        return json.loads(out.splitlines()[-1] if out.startswith("{") else out)
    except ValueError:
        return {"ok": False, "reason": "输出不是 JSON：%s" % out[:160]}


def build_cmds(a) -> dict:
    """algo → (探针命令, 依赖说明)。路径缺失时给 None，由调用方标 skipped。"""
    py = sys.executable
    probes = HERE
    cmds = {
        "mad_weekly": (a.mad_ws, "%s %s --ws %s --top 5" % (py, probes / "mad_probe.py", a.mad_ws)
                       if a.mad_ws else None),
        "general_growth": (a.gg_ws, "%s %s --ws '%s' --top 5" % (py, probes / "general_growth_probe.py", a.gg_ws)
                           if a.gg_ws else None),
        "consensus_gap": (a.cg_dir, "%s %s --dir %s --top 5" % (py, probes / "consensus_gap_probe.py", a.cg_dir)
                          if a.cg_dir else None),
    }
    for algo, root in (("concept_scan", None), ("longxia", None), ("wyckoff", None), ("stock_pool", None)):
        pass  # 契约席由 case 目录注入，见下
    case_root = a.precious
    for algo, sub in (("concept_scan", "concept_scan"), ("longxia", "longxia"),
                      ("wyckoff", "wyckoff"), ("stock_pool", "stock_pool"),
                      ("tda_60", "tda_60")):
        d = Path(case_root) / "case" / sub if case_root and (Path(case_root) / "case" / sub).is_dir() else None
        if algo == "tda_60":
            cmds[algo] = (str(d) if d else None,
                          "%s %s --dir %s --top 5" % (py, probes / "tda_60_probe.py", d) if d else None)
        else:
            cmds[algo] = (str(d) if d else None,
                          "%s %s --algo %s --root %s --top 5" % (py, probes / "picks_contract_probe.py", algo, d)
                          if d else None)
    dash = Path(a.dashboard) if a.dashboard else None
    if a.limit_up_dir:
        cmds["limit_up"] = (a.limit_up_dir, "%s %s --dir %s --top 5" % (py, probes / "limit_up_probe.py", a.limit_up_dir))
    elif dash and (dash / "case" / "_shared" / "limit_up_predictor" / "output").is_dir():
        d = dash / "case" / "_shared" / "limit_up_predictor" / "output"
        cmds["limit_up"] = (str(d), "%s %s --dir %s --top 5" % (py, probes / "limit_up_probe.py", d))
    else:
        cmds["limit_up"] = (None, None)
    if dash and (dash / "case" / "top200_concept").is_dir():
        d = dash / "case" / "top200_concept"
        cmds["top200_concept"] = (str(d), "%s %s --dir %s --top 5" % (py, probes / "top200_probe.py", d))
    else:
        cmds["top200_concept"] = (None, None)
    if dash and (dash / "case" / "unified_screener").is_dir():
        d = dash / "case" / "unified_screener"
        cmds["unified_screener"] = (str(d), "%s %s --dir %s --top 5" % (py, probes / "unified_screener_probe.py", d))
    else:
        cmds["unified_screener"] = (None, None)
    return cmds


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="选股名册自检")
    ap.add_argument("--algos", default=str(REPO / "config" / "pick_algos.json"))
    ap.add_argument("--precious", default=os.environ.get("PRECIOUS_ROOT", ""))
    ap.add_argument("--dashboard", default=os.environ.get("DASHBOARD_ROOT", ""))
    ap.add_argument("--mad-ws", default=os.environ.get("MAD_WS", ""))
    ap.add_argument("--gg-ws", default=os.environ.get("GG_WS", ""))
    ap.add_argument("--cg-dir", default=os.environ.get("CG_DIR", ""))
    ap.add_argument("--limit-up-dir", default=os.environ.get("LIMIT_UP_DIR", ""))
    ap.add_argument("--json", default="")
    a = ap.parse_args(argv)

    cfg = json.load(open(a.algos, encoding="utf-8"))
    cmds = build_cmds(a)
    rows = []
    for item in cfg.get("algos") or []:
        algo = item.get("algo")
        status = item.get("status")
        if status == "out_of_scope":
            rows.append({"algo": algo, "title": item.get("title"), "status": status,
                         "ok": None, "n": 0, "note": "不是个股选股，不跑"})
            continue
        dep, cmd = cmds.get(algo, (None, None))
        if not cmd:
            rows.append({"algo": algo, "title": item.get("title"), "status": status, "ok": None,
                         "n": 0, "note": "本机缺路径（需 --precious/--dashboard 或工作区）"})
            continue
        res = run(cmd)
        rows.append({"algo": algo, "title": item.get("title"), "status": status,
                     "ok": bool(res.get("ok")), "n": len(res.get("picks") or []),
                     "as_of": res.get("as_of") or "",
                     "note": (res.get("meta") or {}).get("note") or res.get("reason") or ""})

    ok = [r for r in rows if r["ok"]]
    missing = [r for r in rows if r["ok"] is False]
    skipped = [r for r in rows if r["ok"] is None]
    lines = ["# 选股名册自检", "",
             "- 可跑 **%d** 个 · 缺件 **%d** 个 · 未跑 **%d** 个" % (len(ok), len(missing), len(skipped)), "",
             "| 算法 | 名册状态 | 探针 | 名单 | 数据日 | 说明 |", "|---|---|---|---|---|---|"]
    for r in rows:
        flag = "ok" if r["ok"] else ("缺件" if r["ok"] is False else "未跑")
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            r["algo"], r["status"], flag, ("%d 只" % r["n"]) if r["ok"] else "-",
            r.get("as_of") or "-", (r.get("note") or "")[:70]))
    text = "\n".join(lines)
    print(text)
    if a.json:
        Path(a.json).write_text(json.dumps({"rows": rows, "ok": len(ok),
                                            "missing": len(missing), "skipped": len(skipped)},
                                           ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())