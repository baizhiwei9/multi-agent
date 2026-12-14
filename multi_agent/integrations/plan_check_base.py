"""判据检查的通用底座：四态构造、时间解析、元信息键、域名工具。

core 只留「任何技能都可能用得上」的小工具；具体判据（新闻引用、通稿正文、
行业排名等）放在各自技能模块里，通过 `plan_accept.register_check` 挂上来。
这样通用框架里跑游戏任务时，字典里不会挂着新闻引用、通稿核对这些判据。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlparse

#: 元信息键不算业务字段
META_KEYS = {"as_of", "source", "missing", "_note", "_synthetic", "note"}


def verdict(status: str, evidence: Optional[Dict[str, Any]] = None,
            confidence: Optional[float] = None) -> Dict[str, Any]:
    """判据结论：四态 + 证据 + 置信度（None 表示交给上层按类型取默认值）。"""
    return {"status": status, "evidence": evidence or {}, "confidence": confidence}


def parse_ts(value: Any) -> Optional[float]:
    """把时间字段解析成 epoch 秒；解析不了返回 None（由调用方判「判不了」）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:  # ISO 优先：带毫秒 / Z 后缀 / +08:00 都能吃
        parsed: Optional[_dt.datetime] = _dt.datetime.fromisoformat(
            text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%d", "%Y/%m/%d", "%Y-%m"):
            try:
                parsed = _dt.datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone(_dt.timedelta(hours=8)))
    return parsed.timestamp()


def url_host(url: Any) -> str:
    """取 host（不含端口、路径、查询串）。"""
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except (ValueError, TypeError):
        return ""


def host_in_domains(host: str, domains: Sequence[str]) -> bool:
    """按域名后缀判归属：`gs.news.cn` 算 news.cn，`fakegov.cn.evil.com` 不算 gov.cn。"""
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)