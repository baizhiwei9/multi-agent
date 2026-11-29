#!/usr/bin/env python3
"""将军成长股拓扑选股 probe：一条命令、stdout 一个统一选股 JSON。

本脚本只**搬运与归一**，不改将军的筛选算法：
链路（`case/general_growth`，见 SKILL.md）在 `config.json` 里已经固化成
`candidates`（方向 → 个股代码）、`directions`（方向指标）、`pick_filter`（截断规则）、
`selection_final`（最终入选行业）。这里按方向原顺序取名单，不动排序。

用法：
    python3 general_growth_probe.py --ws <将军工作区> [--top 5]

输出（stdout，JSON）：
    {"ok": true, "seat": "general_growth", "as_of": "2026-11-27",
     "picks": [{"code", "name", "rank", "score", "reason", "evidence"}],
     "meta": {"source", "directions", "kept_stocks", "listed"}}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DEFAULT_WS = os.environ.get("GG_WS") or os.environ.get("GENERAL_GROWTH_WS") or ""


def _num(val, default=None):
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if out == out else default


def load_config(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"没有 {path}（先跑 general_growth 的 run_report.py）")
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _direction_rows(cfg: dict) -> dict:
    """方向名 → 方向指标（judge/neighbors/g_ttm/pe_ttm/chan_pos/chan_verdict）。"""
    out = {}
    for row in cfg.get("directions") or []:
        if isinstance(row, dict) and row.get("direction"):
            out[str(row["direction"])] = row
    return out


def _stock_rows(cfg: dict) -> dict:
    """代码 → 个股级证据（只有 `directions[].stocks[]` 带 PE/PEG/机构/缠论）。"""
    out = {}
    for row in cfg.get("directions") or []:
        direction = str((row or {}).get("direction") or "")
        for st in (row.get("stocks") or []) if isinstance(row, dict) else []:
            if not isinstance(st, dict):
                continue
            code = str(st.get("code") or "")
            if not code or code in out:
                continue
            chan = st.get("chan") if isinstance(st.get("chan"), dict) else {}
            out[code] = {"direction": direction, "name": str(st.get("name") or ""),
                         "close": _num(st.get("close")),
                         "pe27E": _num(st.get("pe27E")), "g27": _num(st.get("g27")),
                         "orgs": _num(st.get("orgs")),
                         "pe_ttm": _num(st.get("pe_ttm")), "g_ttm": _num(st.get("g_ttm")),
                         "peg27E": _num(st.get("peg27E")), "pegTTM": _num(st.get("pegTTM")),
                         "match": str(st.get("match") or ""),
                         "chan_pos": str(chan.get("位置") or ""),
                         "chan_buy": str(chan.get("最近买点") or "")}
    return out


def _score(st: dict) -> float:
    peg = st.get("peg27E")
    if peg is None:
        peg = st.get("pegTTM")
    return round(1.0 / (1.0 + max(peg, 0.0)), 4) if peg is not None else 0.0


def build_picks(cfg: dict, top: int) -> list:
    """个股级证据优先（`directions.stocks`），不足再按 `candidates` 补代码。

    `candidates` 是最终入选方向但**只有代码**；`directions[].stocks` 带
    PE/PEG/机构/缠论，但每方向最多 2 只（出图上限）。所以先取证据全的，
    再补只有代码的，并在 `evidence.source` 标清口径——不把两种混成一种。
    """
    dirs = _direction_rows(cfg)
    stocks = _stock_rows(cfg)
    top = max(1, int(top))
    picks, seen = [], set()

    for direction in dirs:                                   # 1) 证据全的
        got = 0
        for code, st in stocks.items():
            if st["direction"] != direction or code in seen:
                continue
            if len(picks) >= top:
                return picks
            seen.add(code)
            got += 1
            reason = f"方向「{direction}」"
            if st["match"]:
                reason += f"；{st['match']}"
            if st["chan_pos"]:
                reason += f"；缠论 {st['chan_pos']}"
            if st["orgs"]:
                reason += f"；研报 {int(st['orgs'])} 家"
            ev = {k: st[k] for k in ("direction", "pe27E", "g27", "orgs", "pe_ttm",
                                     "g_ttm", "peg27E", "pegTTM", "match", "chan_pos",
                                     "chan_buy")}
            ev["source"] = "directions"
            picks.append({"code": code, "name": st["name"], "rank": len(picks) + 1,
                          "score": _score(st), "reason": reason, "evidence": ev})
            if got >= 2:
                break

    for direction, codes in (cfg.get("candidates") or {}).items():   # 2) 只有代码的
        meta = dirs.get(direction) or {}
        for code in (codes if isinstance(codes, list) else []):
            code = str(code)
            if not code or code in seen:
                continue
            if len(picks) >= top:
                return picks
            seen.add(code)
            picks.append({"code": code, "name": stocks.get(code, {}).get("name") or "",
                          "rank": len(picks) + 1, "score": 0.0,
                          "reason": f"方向「{direction}」（candidates 口径，个股估值未在 config 中）",
                          "evidence": {"direction": direction, "judge": meta.get("judge"),
                                       "pe_ttm": _num(meta.get("pe_ttm")),
                                       "g_ttm": _num(meta.get("g_ttm")),
                                       "source": "candidates"}})
    return picks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="将军成长股拓扑选股 → stdout JSON")
    ap.add_argument("--ws", default=DEFAULT_WS, help="将军工作区（含 config.json）")
    ap.add_argument("--config", default="", help="或直接给 config.json 路径")
    ap.add_argument("--top", type=int, default=5, help="最多留几只，默认 5")
    a = ap.parse_args(argv)

    path = Path(a.config) if a.config else (Path(a.ws) / "config.json" if a.ws else None)
    if path is None:
        print(json.dumps({"ok": False, "seat": "general_growth",
                          "reason": "未给工作区：用 --ws/--config 或设 GG_WS"},
                         ensure_ascii=False))
        return 0
    try:
        cfg = load_config(path)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "seat": "general_growth",
                          "reason": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 0

    picks = build_picks(cfg, a.top)
    out = {"ok": bool(picks), "seat": "general_growth",
           "as_of": str(cfg.get("asof") or cfg.get("table_asof") or ""),
           "picks": picks,
           "meta": {"source": str(path),
                    "directions": len((cfg.get("directions") or [])),
                    "kept_stocks": (cfg.get("pick_filter") or {}).get("kept_stocks"),
                    "selection_final": cfg.get("selection_final"),
                    "listed": len(picks)}}
    if not picks:
        out["reason"] = "config.json 里 candidates 为空（当日无入选方向，不是程序故障）"
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())