#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一契约探针：任何按 `pick_pool` 契约落盘的选股算法，一条命令转成面板 JSON。

契约（见 `docs/PICK_SKILL_SPEC.md`）：
    <case>/out/picks.json            或
    <WS>/.cache/picks/<algorithm>.json

用法：
    python3 picks_contract_probe.py --algo concept_scan --root <case 目录>
    PICK_ROOT=<case 目录> python3 picks_contract_probe.py --algo longxia
    python3 picks_contract_probe.py --algo wyckoff --fallback-dir <WS>/.cache/picks

输出（stdout，JSON）：
    {"ok": true, "seat": "<algo>", "as_of": "2026-11-27",
     "picks": [{"code","name","rank","score","reason","evidence"}],
     "meta": {"source", "title", "cadence", "note", "n"}}

读不到就 ok:false 并列出探过的路径，**不编名单**。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _ts_code(code: str) -> str:
    code = str(code or "").strip()
    if "." in code or not code.isdigit() or len(code) != 6:
        return code
    if code[0] in "69":
        return code + ".SH"
    if code[0] in "03":
        return code + ".SZ"
    if code[0] in "48":
        return code + ".BJ"
    return code


def candidates(algo: str, root: str, fallback: str) -> list:
    out = []
    if root:
        out += [Path(root) / "out" / "picks.json", Path(root) / "picks.json"]
    if fallback:
        out.append(Path(fallback) / ("%s.json" % algo))
    return out


def load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        payload = json.load(fh)
    if isinstance(payload, list):
        payload = {"picks": payload}
    return payload if isinstance(payload, dict) else {}


def to_panel(payload: dict, algo: str, top: int, source: Path) -> dict:
    rows = payload.get("picks") if isinstance(payload.get("picks"), list) else []
    picks, seen = [], set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        code = _ts_code(row.get("code") or row.get("ts_code") or "")
        if not code or code in seen or len(picks) >= max(1, top):
            continue
        seen.add(code)
        tags = [str(t) for t in (row.get("tags") or []) if str(t).strip()]
        ev = {"industry": row.get("industry") or "",
              "sector_l3": row.get("sector_l3") or "",
              "direction": row.get("direction") or "long",
              "price": row.get("price"), "tags": tags,
              "rank_raw": row.get("rank")}
        reason = row.get("reason") or ""
        if tags:
            reason = (reason + "；" if reason else "") + "、".join(tags)
        picks.append({"code": code, "name": row.get("name") or "",
                      "rank": len(picks) + 1,
                      "score": row.get("score") if isinstance(row.get("score"), (int, float)) else None,
                      "reason": reason, "evidence": ev})
    return {"ok": bool(picks) or payload.get("picks") == [],
            "seat": algo, "as_of": str(payload.get("as_of") or ""), "picks": picks,
            "meta": {"source": str(source), "title": payload.get("title") or algo,
                     "cadence": payload.get("cadence") or "",
                     "note": payload.get("note") or "", "n": len(picks)}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="pick_pool 契约 → 面板 JSON")
    ap.add_argument("--algo", required=True, help="算法 key，如 concept_scan / wyckoff")
    ap.add_argument("--root", default=os.environ.get("PICK_ROOT", ""),
                    help="case 目录（含 out/picks.json）；也可设 PICK_ROOT")
    ap.add_argument("--fallback-dir", default=os.environ.get("PICK_FALLBACK_DIR", ""),
                    help="宿主机兜底目录（含 <algo>.json）；也可设 PICK_FALLBACK_DIR")
    ap.add_argument("--top", type=int, default=5, help="最多几只，默认 5")
    a = ap.parse_args(argv)

    fallback = a.fallback_dir
    if not fallback:
        ws = os.environ.get("STOCK_POOL_WS", "").strip() or os.path.expanduser("~/.openclaw/workspace")
        fallback = os.path.join(ws, ".cache", "picks")

    tried = candidates(a.algo, a.root, fallback)
    for path in tried:
        if not path.is_file():
            continue
        try:
            payload = load(path)
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "seat": a.algo,
                              "reason": "%s 读不了：%s" % (path, exc)}, ensure_ascii=False))
            return 0
        print(json.dumps(to_panel(payload, a.algo, a.top, path), ensure_ascii=False, default=str))
        return 0

    print(json.dumps({"ok": False, "seat": a.algo,
                      "reason": "没找到 picks 契约文件；探过：" + "、".join(str(p) for p in tried)
                                + "。先跑一次该算法（它会写 out/picks.json）"},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())