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
                    "etf": str(row.get("etf") or "").strip(),
                    "kb": str(row.get("kb") or "").strip(),
                    "profile": str(row.get("profile") or "").strip(),
                    "focus": str(row.get("focus") or "").strip(),
                    "checklist": [str(c).strip() for c in (row.get("checklist") or [])
                                  if str(c).strip()],
                    # 研究员可绑技能（选股/择时探针）；缺省空，行为与以前一致
                    "skills": [s for s in (row.get("skills") or [])
                               if isinstance(s, dict)
                               and str(s.get("name") or s.get("path") or "")],
                    "keywords": [str(k).strip() for k in (row.get("keywords") or [])
                                 if str(k).strip()]})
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


def flow_mode(cfg: Optional[Dict[str, Any]] = None) -> str:
    """views_then_debate（默认）| analyst_debate（旧口径）。"""
    cfg = load_config() if cfg is None else cfg
    mode = str(cfg.get("flow") or "views_then_debate").strip().lower()
    return mode if mode in ("views_then_debate", "analyst_debate") else "views_then_debate"


def triage_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """新闻评估配置：enabled / profile / batch_minutes / min_score / limit。"""
    cfg = load_config() if cfg is None else cfg
    raw = cfg.get("triage") or {}
    return {"enabled": bool(raw.get("enabled", True)),
            "profile": str(raw.get("profile") or "detective_fast"),
            "batch_minutes": max(1, int(raw.get("batch_minutes") or 5)),
            "min_score": float(raw.get("min_score", 6)),
            "limit": max(1, int(raw.get("limit") or 12))}


def audit_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """辩论后的审计/风控复核：enabled / capability / action / name。"""
    cfg = load_config() if cfg is None else cfg
    raw = cfg.get("audit") or {}
    return {"enabled": bool(raw.get("enabled", True)),
            "capability": str(raw.get("capability") or "audit"),
            "action": str(raw.get("action") or "review"),
            "name": str(raw.get("name") or "审计/风控")}


def kb_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """角色知识库配置：enabled / dirs / rag{cmd, top_k, chunk_chars, max_chars}。"""
    cfg = load_config() if cfg is None else cfg
    raw = cfg.get("kb") or {}
    rag = raw.get("rag") or {}
    dirs = {str(k): str(v) for k, v in (raw.get("dirs") or {}).items()
            if str(k).strip() and str(v).strip()}
    return {"enabled": bool(raw.get("enabled", True)),
            "dirs": dirs,
            "rag": {"cmd": str(rag.get("cmd") or os.environ.get("KB_RAG_CMD") or "").strip(),
                    "top_k": max(1, int(rag.get("top_k") or 3)),
                    "chunk_chars": max(120, int(rag.get("chunk_chars") or 500)),
                    "max_chars": max(300, int(rag.get("max_chars") or 1600))}}


def kb_dirs_for(role: str, person: Optional[Dict[str, Any]] = None,
                cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """角色可绑**多个**知识库目录：条目里的 `kb` 支持字符串或列表，其次 `kb.dirs[role]`。

    一个角色绑一堆库的场景（技能自带多个知识库）原来做不到——`kb` 只当字符串读，
    写成列表会被 str() 成 "['a', 'b']" 然后当作不存在的目录静默丢掉。
    """
    cfg = load_config() if cfg is None else cfg
    raw = (person or {}).get("kb")
    if raw is None:
        raw = kb_dir(role, cfg=cfg)
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out: List[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def skill_specs_for(role: str, person: Optional[Dict[str, Any]] = None,
                    cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """角色绑定的技能：`skills` 列表，每项 {name, path, sections[], max_chars}。"""
    cfg = load_config() if cfg is None else cfg
    rows = (person or {}).get("skills")
    if rows is None:
        rows = ((cfg.get("skills") or {}).get("roles") or {}).get(str(role or "")) or []
    if isinstance(rows, dict):
        rows = [rows]
    return [r for r in (rows or []) if isinstance(r, dict) and str(r.get("path") or "").strip()]


def kb_dir(role: str, specs: Optional[List[Dict[str, str]]] = None,
           cfg: Optional[Dict[str, Any]] = None) -> str:
    """每个角色自己的知识库目录：分析师条目的 kb 优先，其次 kb.dirs[role]。"""
    cfg = load_config() if cfg is None else cfg
    role = str(role or "").strip()
    if not role:
        return ""
    rows = specs if specs is not None else analyst_specs(cfg)
    hit = next((s for s in rows if s.get("id") == role), None)
    if hit and hit.get("kb"):
        return str(hit["kb"])
    return str((kb_cfg(cfg)["dirs"] or {}).get(role) or "")


def route_events(events, specs, topic=""):
    """Coordinator 按每位研究员的 keywords 分发事件。

    返回 {analyst_id: [events]}, unmatched=[events]；一条事件可命中多人（群发）。
    """
    out = {s["id"]: [] for s in specs}
    unmatched = []
    for ev in events or []:
        blob = " ".join(str(ev.get(k) or "") for k in
                        ("title", "summary", "text", "content", "event"))
        hits = []
        for s in specs:
            kws = [str(k) for k in (s.get("keywords") or []) if str(k).strip()]
            if any(k in blob for k in kws):
                hits.append(s["id"])
        if not hits:
            unmatched.append(ev)
        for hid in hits:
            out.setdefault(hid, []).append(ev)
    return out, unmatched
