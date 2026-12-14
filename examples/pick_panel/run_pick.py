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

合并规则在代码里，不交给模型（三层，互不推导）：
  ① 闸门：只给 stance 的择时席说了算；
  ② 数据日校验：以各席 as_of 最早者为基准，晚于基准的席位报警（不改名单）；
  ③ 候选池：并集去重，按「几席命中 + 平均 rank」排序 —— **不要求重合**。
     各算法入口不同，零交集是正常现象，不能当成「没有买点」的证据。

退出码：全部席位 ok → 0；有 degraded → 1。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from examples.detective_panel import skill_bind, skill_exec   # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judge as judge_mod                                   # noqa: E402
import memory_hook                                          # noqa: E402

CONFIG = REPO / "config" / "pick_panel.json"

#: 吃 pick_pool 契约定（out/picks.json 或 .cache/picks/<algo>.json）的席位
CONTRACT_ROLES = {"researcher_concept_scan": "concept_scan",
                  "researcher_longxia": "longxia",
                  "researcher_wyckoff": "wyckoff",
                  "researcher_stock_pool": "stock_pool"}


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


def norm_date(d: str) -> str:
    """各席 as_of 写法不一（20261127 / 2026-11-27），比较前先归一。"""
    d = str(d or "").strip()
    if len(d) == 8 and d.isdigit():
        return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])
    return d


def attach_fund(codes: list) -> dict:
    """对候选票跑一次 fundamental_probe（AKShare 财报），返回 code → fund dict。

    财报是慢源（每只 1 次请求），只对候选池跑，不对全市场跑。
    """
    if not codes:
        return {}
    probe = Path(__file__).resolve().parent / "fundamental_probe.py"
    cmd = [sys.executable, str(probe), "--codes", ",".join(codes), "--top", str(len(codes))]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        data = json.loads((proc.stdout or "").strip() or "{}")
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return {}
    return {p["code"]: (p.get("evidence") or {}).get("fund") or {}
            for p in (data.get("picks") or []) if p.get("code")}


def attach_val(codes: list) -> dict:
    """跑 valuation_pct_probe，返回 code → val dict（只作提示）。"""
    if not codes:
        return {}
    probe = Path(__file__).resolve().parent / "valuation_pct_probe.py"
    cmd = [sys.executable, str(probe), "--codes", ",".join(codes), "--top", str(len(codes))]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        data = json.loads((proc.stdout or "").strip() or "{}")
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return {}
    return {p["code"]: (p.get("evidence") or {}).get("val") or {}
            for p in (data.get("picks") or []) if p.get("code")}


def as_of_check(rows: list) -> dict:
    """数据日校验：取各席 as_of 的最小值当基准日，晚于基准日的席位标出来。

    「不同算法本来就不该重合」——但**数据日不同日**会让并排比较失真，
    所以这里只报警、不改名单。
    """
    dated = []
    for row in rows:
        d = norm_date((row.get("data") or {}).get("as_of"))
        if len(d) == 10 and d[4] == "-":
            dated.append((row, d))
    if not dated:
        return {"baseline": "", "mismatch": [], "checked": 0}
    base = min(d for _, d in dated)
    mis = []
    for row, d in dated:
        if d == base:
            continue
        try:
            lag = (datetime.date.fromisoformat(d) - datetime.date.fromisoformat(base)).days
        except ValueError:
            lag = None
        mis.append({"role": row["role"], "name": row.get("name"), "as_of": d,
                    "baseline": base, "lag_days": lag})
    return {"baseline": base, "mismatch": mis, "checked": len(dated)}


def pool(rows: list, top: int) -> list:
    """候选池：并集去重，按「几席命中 + 平均 rank」排，**不要求重合**。

    重合度低不是缺陷：不同算法入口不同，本来就该选出不同的票。
    方向字段（long/short）保留，合并时不把弃选票混进可以买的语境。
    """
    by_code: dict = {}
    for row in rows:
        data = row.get("data") or {}
        asof = norm_date(data.get("as_of"))
        for pick in data.get("picks") or []:
            code = str(pick.get("code") or "")
            if not code:
                continue
            rec = by_code.setdefault(code, {"code": code, "name": pick.get("name") or "",
                                            "seats": [], "ranks": [], "reasons": [],
                                            "directions": set(), "evidence": []})
            if row["role"] not in rec["seats"]:
                rec["seats"].append(row["role"])
            rec["ranks"].append(int(pick.get("rank") or 99))
            if pick.get("reason"):
                rec["reasons"].append("%s：%s" % (row.get("name") or row["role"], pick["reason"]))
            d = str((pick.get("evidence") or {}).get("direction") or "long")
            rec["directions"].add(d)
            ev_full = dict(pick.get("evidence") or {})
            ev_full.update({"seat": row["role"], "as_of": asof, "score": pick.get("score")})
            rec["evidence"].append(ev_full)
    out = []
    for rec in by_code.values():
        rec["seats_n"] = len(rec["seats"])
        rec["avg_rank"] = round(sum(rec["ranks"]) / max(1, len(rec["ranks"])), 2)
        rec["direction"] = "short" if rec["directions"] == {"short"} else "long"
        rec["tier"] = "多席" if rec["seats_n"] >= 2 else "单席"
        rec["directions"] = sorted(rec["directions"])
        out.append(rec)
    out.sort(key=lambda r: (r["direction"] != "long", -r["seats_n"], r["avg_rank"], r["code"]))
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


def report(rows: list, pool_rows: list, gate_rows: list, asof: dict, today: str,
           verdicts: list | None = None) -> str:
    lines = ["# 选股面板 · 候选池（%s）" % today, "",
             "- 数据：各席探针（stdout JSON）；本入口不调大模型，0 token",
             "- 各席入口不同，名单不重合是**正常现象**；下表是并集候选池，不是共识名单", ""]
    lines += ["## 一、闸门（择时席说了算）", ""]
    if not gate_rows:
        lines.append("- 本局没有择时席")
    for g in gate_rows:
        flag = "**不同意开仓**" if g["stance"] != "hold" else "允许持有"
        lines.append("- %s：%s（%s）" % (g["name"], flag, g["reason"] or "未给理由"))
    lines += ["", "## 二、数据日校验", ""]
    if not asof.get("checked"):
        lines.append("- 各席都没给 as_of，无法校验")
    else:
        lines.append("- 基准日 **%s**（取各席最早）" % asof["baseline"])
        for m in asof.get("mismatch") or []:
            lines.append("- ⚠ %s 的数据日是 %s，晚 %s 天 —— 与基准日不同日，跨席比较要打折"
                         % (m["name"], m["as_of"], m.get("lag_days")))
        if not asof.get("mismatch"):
            lines.append("- 各席数据日一致")
    lines += ["", "## 三、候选池（并集去重，不要求重合）", ""]
    if not pool_rows:
        lines.append("- 没有可用名单（各席 picks 为空）")
    for i, m in enumerate(pool_rows, 1):
        d = "弃选" if m["direction"] == "short" else "备选"
        lines.append("%d. %s %s · %s（%s 席，平均 rank %.1f）" % (
            i, m["code"], m["name"], d, m["seats_n"], m["avg_rank"]))
        for r in m["reasons"][:2]:
            lines.append("   - %s" % r[:160])
    lines += ["", "## 四、逐票「能不能买」（规则判，不是模型判）", ""]
    if not verdicts:
        lines.append("- 没有候选票，无从判")
    else:
        lines += ["| 标的 | 来源席 | 结论 | 依据 |", "|---|---|---|---|"]
        for v in verdicts:
            seats = "、".join(s.split("_")[-1] for s in (v.get("seats") or []))
            why = v.get("why") or ""
            if v.get("note"):
                why += "；" + v["note"]
            if v.get("gate"):
                why += "；" + v["gate"]
            lines.append("| %s %s | %s | **%s** | %s |" % (v.get("code"), v.get("name") or "",
                                                          seats, v.get("verdict"), why))
    lines += ["", "## 五、各席状态", ""]
    lines += ["| 席位 | 数据日 | 名单 | 状态 |", "|---|---|---|---|"]
    for row in rows:
        data = row.get("data") or {}
        n = len(data.get("picks") or [])
        lines.append("| %s | %s | %s | %s |" % (
            row.get("name"), data.get("as_of") or "-",
            f"{n} 只" if not data.get("stance") else f"stance={data.get('stance')}",
            "ok" if row.get("ok") else "degraded"))
    return "\n".join(lines)


def memory_section(mem: dict) -> str:
    """决策记忆段落：只贴数字与状态，不复述判断（判断在上面的表里）。"""
    lines = ["", "## 六、决策记忆", ""]
    rec = mem.get("record") or {}
    if rec:
        lines.append("- 本批落盘 %d 条；非「可买」跳过 %d 条；落库失败 %d 条"
                     % (rec.get("recorded_count", 0), rec.get("skipped_count", 0),
                        rec.get("failed_count", 0)))
        for item in (rec.get("recorded") or [])[:5]:
            lines.append("  - %s → 到期 %s（id=%s）" % (item.get("code"), item.get("due_date"),
                                                     item.get("id")))
        if rec.get("missing_price"):
            lines.append("- 缺决策日收盘价 %d 只（已落盘，到期按 missing_price_at 跳过）：%s"
                         % (len(rec["missing_price"]),
                            "、".join(str(x.get("code")) for x in rec["missing_price"][:8])))
        if not rec.get("ok", True):
            lines.append("- ⚠️ 落库失败：%s"
                         % "；".join("%s %s" % (x.get("code"), x.get("why"))
                                    for x in (rec.get("failed") or [])[:5]))
    recall = mem.get("recall") or {}
    if recall:
        lines.append("")
        lines.append("**历史判断**")
        lines.append(memory_hook.brief(recall.get("items") or []))
    settle = mem.get("settle") or {}
    if settle:
        lines.append("")
        lines.append("- 结算：新增 %s 条，未到期 %s 条，缺价跳过 %s 条"
                     % (settle.get("settled_count", 0), settle.get("not_due_count", 0),
                        len(settle.get("skipped") or [])))
        if not settle.get("ok", True):
            lines.append("- 结算失败：%s" % settle.get("error"))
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
    ap.add_argument("--case", action="append", default=[],
                    help="契约型席位的 case 目录，形如 algo=路径（可多次）")
    ap.add_argument("--allow-degraded", action="store_true",
                    help="有席位 degraded 也返回 0（组名单时用；验收不要加这个）")
    ap.add_argument("--val", action="store_true",
                    help="对候选池跑 PE/PB 近五年分位（只作提示，不进否决链）")
    ap.add_argument("--fund", action="store_true",
                    help="对候选池跑一次财报摘要（AKShare），把基本面维度并入判定")
    ap.add_argument("--json", default="", help="完整结果落盘")
    ap.add_argument("--report", default="", help="Markdown 报告落盘")
    ap.add_argument("--memory-db", default="", help="决策记忆库（启用后出名单即落盘）")
    ap.add_argument("--memory-horizon", type=int, default=20,
                    help="决策持有期（自然日；memory 不按交易日历推 due_date）")
    ap.add_argument("--run-id", default="", help="决策 run_id；缺省用 pick-<数据日>（同日幂等）")
    ap.add_argument("--recall", type=int, default=0, metavar="N",
                    help="开局先回看每只候选最近 N 条决策（需 --memory-db）")
    ap.add_argument("--settle-json", default="",
                    help="到期结算的价格文件（{prices:{code:{date:price}}}；需 --memory-db）")
    a = ap.parse_args(argv)

    cfg = load(Path(a.config))
    today = os.environ.get("SKILL_DATE") or ""
    seats = cfg.get("seats") or {}
    wanted = a.seat or list(seats.keys())
    cases = {}
    for item in a.case:
        if "=" in item:
            k, v = item.split("=", 1)
            cases[k.strip()] = v.strip()
    env_by_role = {"researcher_mad": {"MAD_WS": a.mad_ws},
                   "researcher_general_growth": {"GG_WS": a.gg_ws},
                   "researcher_consensus_gap": {"CG_DIR": a.gap_dir},
                   "researcher_ac1vmd": {"AC1_SCRIPT": a.ac1_script or default_ac1_script()}}
    for role, algo in CONTRACT_ROLES.items():
        if role in seats:
            env_by_role[role] = {"PICK_ROOT": cases.get(algo)
                                 or os.environ.get("PICK_ROOT_%s" % algo.upper(), "")}

    rows = []
    for role in wanted:
        if role not in seats:
            raise SystemExit(f"没有席位 {role}；可选：{', '.join(seats)}")
        rows.append(run_seat(role, seats[role], today, env_by_role))

    merge_cfg = cfg.get("merge") or {}
    asof = as_of_check(rows)
    pool_rows = pool(rows, int(merge_cfg.get("top") or 5))
    if a.fund and pool_rows:
        fund_map = attach_fund([r["code"] for r in pool_rows])
        for rec in pool_rows:
            f = fund_map.get(rec["code"])
            if f:
                # 财报是报告期，不是行情日：只带 report_period，不写进 as_of，
                # 否则会被数据日校验当成「晚 N 天」而误判成等确认
                rec.setdefault("evidence", []).append(
                    {"fund": f, "tags": ["财报"], "report_period": f.get("report_period") or ""})

    if a.val and pool_rows:
        val_map = attach_val([r["code"] for r in pool_rows])
        for rec in pool_rows:
            v = val_map.get(rec["code"])
            if v:
                rec.setdefault("evidence", []).append({"val": v, "tags": ["估值分位"]})

    gate_rows = gates(rows)
    stance = str((gate_rows[0] if gate_rows else {}).get("stance") or "")
    verdicts = judge_mod.judge_pool(pool_rows, {}, asof.get("baseline") or "", stance)

    # 决策记忆：落盘口径在 memory_hook 里（只记「可买」，price_at 只取决策日收盘）
    mem = {}
    if a.memory_db:
        baseline = asof.get("baseline") or ""
        rid = a.run_id or "pick-%s" % (baseline or today or "today")
        if a.recall:
            mem["recall"] = memory_hook.recall_pool(pool_rows, a.memory_db, int(a.recall))
        if a.settle_json:
            mem["settle"] = memory_hook.settle_from_file(a.memory_db, a.settle_json, baseline)
        mem["record"] = memory_hook.record_pool(
            pool_rows, verdicts, db_path=a.memory_db, run_id=rid,
            horizon_days=int(a.memory_horizon), as_of=baseline)

    text = report(rows, pool_rows, gate_rows, asof, today or "未给日期", verdicts)
    if mem:
        text += memory_section(mem)

    out = {"as_of_baseline": asof.get("baseline"),
           "as_of_mismatch": asof.get("mismatch") or [],
           "seats": [{"role": r["role"], "name": r["name"], "ok": r["ok"],
                      "as_of": (r.get("data") or {}).get("as_of"),
                      "picks": (r.get("data") or {}).get("picks") or [],
                      "stance": (r.get("data") or {}).get("stance"),
                      "reason": (r.get("data") or {}).get("reason")
                      or (r["results"][0].get("reason") if r["results"] else ""),
                      "bind_chars": r["bind_chars"]} for r in rows],
           "gates": gate_rows, "pool": pool_rows, "verdicts": verdicts,
           "memory": mem}
    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    if a.report:
        Path(a.report).write_text(text, encoding="utf-8")
    print(text)
    if a.allow_degraded:
        return 0
    return 0 if all(r["ok"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())