#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全市场风险偏好评分探针：把 DataHub 的「数字 + 文字版」原样交给风控席。

数据由 DataHub 与 AKData 双源提供，评分入口在 DataHub（`data_hub/stocks/risk`）：

    market_risk_score()   → 积分（总分/档位/仓位上限/红灯/三层/逐因子）
    market_risk_text()    → 文字版（给 AI 直接读，逐字保留）

探针不重算、不改口径、不补缺失项；缺什么就在 `missing` 里照实说。

输出（stdout JSON）：

    {"ok": true, "seat": "market_risk_score", "as_of": "2026-11-27",
     "score": 57.0, "grade": "高风险", "position_cap": 20, "stance": "...",
     "red_flag_hit": true, "red_flags": [...], "missing": [...],
     "weight_scale": 1.1494, "text": "<文字版原文>",
     "meta": {"source": "data_hub.stocks.risk", "data_home": "..."}}

取不到 / 口径跑不起来 → `{"ok": false, "reason": ...}`，退出码 1，让上层 degraded，
绝不返回一个“看着正常”的分数。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _datahub_root(explicit: str = "") -> Path:
    """找 datahub-multi-tier 的 checkout。

    顺序：`--datahub-path` → `DATAHUB_PATH` / `DATAHUB_ROOT` → 从本仓向上最多 6 层
    找 `datahub-multi-tier`（兼容「并排」与 `projects/AnchorStructor/` 两种布局）。
    找不到就返回显式路径，让导入失败时把路径写进原因，而不是静默换源。
    """
    for raw in (explicit, os.environ.get("DATAHUB_PATH", ""),
                os.environ.get("DATAHUB_ROOT", "")):
        text = str(raw or "").strip()
        if text:
            return Path(text).expanduser().resolve()
    node = REPO_ROOT
    for _ in range(6):
        cand = node / "datahub-multi-tier"
        if cand.is_dir():
            return cand.resolve()
        if node.parent == node:
            break
        node = node.parent
    return (REPO_ROOT.parent / "datahub-multi-tier").resolve()


def probe(as_of: str = "", datahub_path: str = "") -> dict:
    root = _datahub_root(datahub_path)
    if not root.is_dir():
        raise RuntimeError(f"找不到 datahub-multi-tier：{root}（用 --datahub-path 或 DATAHUB_PATH 指定）")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    day = (as_of or "").strip() or None
    # data_hub 的采集器有的直接 print（不走 logging）。stdout 是技能契约，必须只留 JSON：
    # 把取数期间所有杂音导到 stderr，失败原因仍在 reason / 日志里可见。
    with contextlib.redirect_stdout(sys.stderr):
        from data_hub.stocks.risk import market_risk_score, market_risk_text   # 延迟导入
        score = market_risk_score(as_of=day)
        text = market_risk_text(as_of=day)
        # 自证：隔离 HOME 后最容易在这里悄悄换库；路径变了要能一眼看见
        try:
            from data_hub.core.dbpath import resolve_db_path
            data_home = str(resolve_db_path())
        except Exception:  # noqa: BLE001 - 取不到就退回 checkout，不编路径
            data_home = os.environ.get("DATAHUB_HOME") or str(root)
    return {
        "ok": True,
        "seat": "market_risk_score",
        "as_of": score.get("as_of_readable") or score.get("as_of"),
        "as_of_raw": score.get("as_of"),
        "score": score.get("score"),
        "grade": score.get("grade"),
        "position_cap": score.get("position_cap"),
        "stance": score.get("stance"),
        "red_flag_hit": score.get("red_flag_hit"),
        "red_flags": score.get("red_flags") or [],
        "missing": score.get("missing") or [],
        "weight_scale": score.get("weight_scale"),
        "layers": score.get("layers") or {},
        "coverage": score.get("coverage") or {},
        "text": text,
        "meta": {"source": "data_hub.stocks.risk", "data_home": data_home},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="全市场风险偏好评分（DataHub 官方口径）")
    ap.add_argument("--as-of", default="", help="交易日 YYYY-MM-DD；省略 → 最近交易日")
    ap.add_argument("--datahub-path", default="", help="datahub-multi-tier 路径（缺省自动找）")
    ap.add_argument("--json", action="store_true", help="兼容旧调用；输出始终是 JSON")
    a = ap.parse_args(argv)
    try:
        out = probe(a.as_of, a.datahub_path)
    except Exception as exc:  # noqa: BLE001 - 取不到就把原因写进 stdout，让上层看见
        print(json.dumps({"ok": False, "seat": "market_risk_score",
                          "reason": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
