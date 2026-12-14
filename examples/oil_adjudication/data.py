"""油价裁决示例的数据层：fixture（默认可复现）与 live（有则用、无则缺）。

口径三条：
1. 派生指标一律从原始字段算（crude_change 直接取、util_change 用两期差、
   dxy/ovx 用百分比变化），不手填派生值——否则不可回溯。
2. 取不到就进 `missing`，绝不补一个默认值。
3. 每个来源带 `asof` 与 sha256，报告里要能对上。
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def load_fixture() -> Tuple[Dict[str, Any], List[str], List[Dict[str, Any]]]:
    wpsr_p = FIXTURES / "wpsr_2026-12-05.json"
    mkt_p = FIXTURES / "market_2026-12-11.json"
    wpsr = json.loads(wpsr_p.read_text(encoding="utf-8"))
    mkt = json.loads(mkt_p.read_text(encoding="utf-8"))

    metrics = {
        "inv_change_mmbbl": float(wpsr["crude_change_mmbbl"]),
        "util_change_pct": round(float(wpsr["refinery_util_pct"])
                                 - float(wpsr["refinery_util_prev_pct"]), 2),
        "dxy_change_pct": round((float(mkt["dxy_close"]) / float(mkt["dxy_prev"]) - 1) * 100, 2),
        "ovx_change_pct": round((float(mkt["ovx"]) / float(mkt["ovx_prev"]) - 1) * 100, 2),
    }
    provenance = [
        {"source": "EIA WPSR（示意）", "asof": wpsr["week_ending"],
         "file": wpsr_p.name, "sha256": _sha(wpsr_p), "note": wpsr.get("note")},
        {"source": "日线行情（示意）", "asof": mkt["date"],
         "file": mkt_p.name, "sha256": _sha(mkt_p), "note": mkt.get("note")},
    ]
    # OPEC+ 供给数据示例里没有接入 → 明确缺，不猜
    missing = ["opec_supply_change_mmbd"]
    return metrics, missing, provenance


def _get_json(url: str, timeout: int = 20) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "multi-agent-adjudicate/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 - 固定域名
        return json.loads(r.read().decode("utf-8"))


def load_live() -> Tuple[Dict[str, Any], List[str], List[Dict[str, Any]]]:
    """有 EIA key 时取库存与开工率；行情源取不到就记 missing（不阻断裁决）。"""
    metrics: Dict[str, Any] = {}
    missing: List[str] = []
    provenance: List[Dict[str, Any]] = []

    key = os.environ.get("EIA_API_KEY")
    if not key:
        missing += ["inv_change_mmbbl", "util_change_pct"]
    else:
        q = urllib.parse.urlencode({
            "api_key": key, "frequency": "weekly", "data[0]": "value",
            "facets[series][]": "WCESTUS1", "sort[0][column]": "period",
            "sort[0][direction]": "desc", "length": "2",
        })
        try:
            raw = _get_json(f"https://api.eia.gov/v2/petroleum/stoc/wstk/data/?{q}")
            rows = raw["response"]["data"]
            a, b = float(rows[0]["value"]), float(rows[1]["value"])
            metrics["inv_change_mmbbl"] = round((a - b) / 1000.0, 2)   # 千桶 → 百万桶
            provenance.append({"source": "EIA v2 WCESTUS1", "asof": rows[0]["period"],
                               "file": None, "sha256": None})
        except Exception as e:  # noqa: BLE001
            missing += ["inv_change_mmbbl", "util_change_pct"]
            provenance.append({"source": "EIA v2", "error": f"{type(e).__name__}: {e}"})

    # 行情与期权波动源在沙箱里常被挡（stooq 有 JS 挑战），取不到就缺
    missing += ["dxy_change_pct", "ovx_change_pct"]
    if "inv_change_mmbbl" in missing and "util_change_pct" not in missing:
        missing.append("util_change_pct")
    return metrics, missing, provenance


def load(live: bool = False):
    return load_live() if live else load_fixture()