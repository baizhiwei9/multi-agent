"""panel 配置：几场 debate、几个分析师、各自的行业与 ETF —— 全在 config/detective_panel.json。

改配置就能加人/加场次，不用改代码：
    {"analysts": [{"id": "analyst_electronics", "name": "电子",
                   "sector": "电子（半导体）", "etf": "sz159995"}, ...],
     "debates": "per_seat" | 2 | {"sessions": [...]},
     "rounds": 3}
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = ROOT / "config" / "detective_panel.json"

#: 配置缺失时的兜底（与旧行为一致：电子、医药两位分析师）
DEFAULT_ANALYSTS: List[Dict[str, str]] = [
    {"id": "analyst_electronics", "name": "电子", "sector": "电子（半导体）", "etf": "sz159995"},
    {"id": "analyst_pharma", "name": "医药", "sector": "医药", "etf": "sh512010"},
    {"id": "analyst_macro", "name": "宏观", "sector": "宏观（上证指数）", "etf": "sh000001"},
    {"id": "analyst_ai", "name": "AI", "sector": "AI（人工智能）", "etf": "sz159819"},
]


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    p = Path(path or os.environ.get("PANEL_CONFIG") or DEFAULT_PATH)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SystemExit(f"panel 配置不是合法 JSON：{p}（{exc}）")


def analyst_specs(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """分析师清单：条数就是 Worker 数，加一条就多一个人，不需要改代码。"""
    cfg = load_config() if cfg is None else cfg
    rows = cfg.get("analysts") or DEFAULT_ANALYSTS
    out: List[Dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("id") or "").strip():
            continue
        rid = str(row["id"]).strip()
        out.append({"id": rid,
                    "name": str(row.get("name") or rid),
                    "sector": str(row.get("sector") or row.get("name") or rid),
                    "etf": str(row.get("etf") or "").strip()})
    return out or list(DEFAULT_ANALYSTS)


def active_specs(cfg: Optional[Dict[str, Any]] = None,
                 wanted: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """本次派谁上场：wanted（命令行）> 配置的 active > 全部。

    选人时 id 与 name 都认（`analyst_macro` 或 `宏观`）；写错的名字直接报错，
    不静默换人——选错研究员比报错更糟。
    """
    cfg = load_config() if cfg is None else cfg
    specs = analyst_specs(cfg)
    picked = [str(w).strip() for w in (wanted or []) if str(w).strip()]
    if not picked:
        picked = [str(w).strip() for w in (cfg.get("active") or []) if str(w).strip()]
    if not picked:
        return specs
    out: List[Dict[str, str]] = []
    unknown: List[str] = []
    for word in picked:
        bare = word.split("·")[-1]          # 「分析师·医药」也认
        hit = next((s for s in specs
                    if word in (s["id"], s["name"]) or bare == s["name"]), None)
        if hit is None:
            unknown.append(word)
        elif hit not in out:
            out.append(hit)
    if unknown:
        names = "、".join(f"{s['id']}({s['name']})" for s in specs)
        raise SystemExit(f"找不到研究员：{'、'.join(unknown)}；可选：{names}")
    return out


def sector_etfs(cfg: Optional[Dict[str, Any]] = None,
                specs: Optional[List[Dict[str, str]]] = None) -> List[tuple]:
    """(行业名, ETF 代码)：按本次上场的研究员取，空的算 missing。"""
    rows = specs if specs is not None else analyst_specs(cfg)
    return [(s["sector"], s["etf"]) for s in rows if s["etf"]]
