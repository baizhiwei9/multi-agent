"""财务日历（财报披露日）：验证官的时间骨架。

为什么单开一层
--------------
事件官（:mod:`multi_agent.frameworks.events.officer`）扫的是**机制日历**
（指数调仓、期权到期、季末结算）；财报披露日是另一类东西：

    · 它有固定的**季节性窗口**（北美云厂商 Q4 集中在 1 月底—2 月初），
      所以能提前一两个月写进裁决；
    · 它的**具体日期**只能来自公告或数据源，不能凭记忆填；
    · 它是「云厂商 capex 指引」这类验证点的落点——不是新闻事件。

本模块因此把两者分开：``windows``（季节窗口，规则路，0 token）+
``facts``（数据源给的具体披露日，必须带 source）。两条都保留 ``verify``，
没有核验方式的条目直接丢弃。窗口与具体日期重叠时**具体日期优先**。
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

DEFAULT_WINDOWS = "config/events/earnings_windows.json"

#: 财报日历的两种来源：具体披露日 / 季节窗口
KIND_FACT = "fact"
KIND_WINDOW = "window"


def parse_day(value: Any) -> date:
    """认 date / datetime / 'YYYY-MM-DD' / 'YYYYMMDD'；认不出就抛。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"日期认不出：{value!r}")


def load_windows(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """读季节窗口规则；文件缺失/损坏返回空表（不抛，日历可以只有事实路）。"""
    target = Path(path or DEFAULT_WINDOWS)
    if not target.is_absolute():
        # 从仓库根找：本文件位于 multi_agent/frameworks/events/
        target = Path(__file__).resolve().parents[3] / target
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    rows = data.get("windows") if isinstance(data, dict) else data
    return [r for r in (rows or []) if isinstance(r, dict)]


def _window_span(rule: Dict[str, Any], year: int) -> List[tuple]:
    """把一条规则展开成 ``[(start, end), ...]``：每个月份一个窗口。"""
    spans: List[tuple] = []
    day_from = int(rule.get("day_from") or 1)
    day_to = int(rule.get("day_to") or day_from)
    for month in rule.get("months") or []:
        try:
            m = int(month)
            start = date(year, m, day_from)
        except (TypeError, ValueError):
            continue
        if day_to >= day_from:
            try:
                end = date(year, m, day_to)
            except ValueError:
                continue
        else:                                    # 跨月：到次月 day_to
            nxt = date(year + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1)
            end = date(nxt.year, nxt.month, day_to)
        spans.append((start, end))
    return spans


def _event(rule: Dict[str, Any], day: date, kind: str) -> Dict[str, Any]:
    """规则 → 一条日历事件（窗口类）。"""
    return {
        "date": day.isoformat(),
        "event": str(rule.get("label") or "财报窗口")[:120],
        "kind": kind,
        "basis": str(rule.get("basis") or "财报披露的季节性窗口（历史区间，非确定日期）"),
        "verify": str(rule.get("verify") or "").strip(),
        "source": "window-rule",
        "market": str(rule.get("market") or "").upper(),
        "symbols": list(rule.get("symbols") or []),
        "fiscal_period": str(rule.get("fiscal_period") or ""),
    }


def from_windows(today: Any, windows: Sequence[Dict[str, Any]],
                 back: int = 30, ahead: int = 30) -> List[Dict[str, Any]]:
    """把季节窗口裁到 ``[today-back, today+ahead]``，产出窗口事件。"""
    base = parse_day(today)
    lo, hi = base - timedelta(days=int(back)), base + timedelta(days=int(ahead))
    out: List[Dict[str, Any]] = []
    for rule in windows:
        if not str(rule.get("verify") or "").strip():   # 没核验方式的窗口一律不要
            continue
        for year in (lo.year - 1, lo.year, hi.year):
            for start, end in _window_span(rule, year):
                if end < lo or start > hi:
                    continue
                out.append(_event(rule, max(start, lo), KIND_WINDOW))
    return out


def _row_event(row: Dict[str, Any], market: str) -> Dict[str, Any]:
    """数据源一行 → 一条事实事件。"""
    day = str(row.get("obs_date") or row.get("date") or "")[:10]
    symbol = str(row.get("symbol") or "").strip().upper()
    name = str(row.get("name") or "").strip()
    period = str(row.get("fiscal_period") or "").strip()
    session = str(row.get("session") or "").strip()
    label = f"{name or symbol}({symbol}) 披露 {period or '财报'}".strip()
    return {
        "date": day,
        "event": label[:120],
        "kind": KIND_FACT,
        "basis": "财报日历数据源给出的披露日",
        "verify": ("查公司 IR / 交易所公告确认披露时间"
                   if market == "US" else "查巨潮资讯预约披露时间表"),
        "source": str(row.get("source") or "datahub"),
        "market": market,
        "symbol": symbol,
        "symbols": [symbol] if symbol else [],
        "fiscal_period": period,
        "session": session,
    }


class EarningsCalendar:
    """财务日历：季节窗口 + 数据源事实日（两路互不冒充）。"""

    name = "earnings-calendar"

    def __init__(self, today: Any = None,
                 fetch: Optional[Callable[..., List[Dict[str, Any]]]] = None,
                 hub_cmd: Optional[str] = None,
                 windows_path: Optional[str] = None,
                 back: int = 30, ahead: int = 30,
                 markets: Sequence[str] = ("us", "cn")) -> None:
        """
        Args:
            today: 基准日；None 用当天。
            fetch: 注入取数函数 ``fetch(market=, start=, end=) -> list[dict]``。
            hub_cmd: DataHub 查询命令模板（``{dataset}`` / ``{start}`` / ``{end}`` 占位），
                例如 ``python /path/api.py query {dataset} --start {start} --end {end}``。
            windows_path: 季节窗口规则文件。
            back / ahead: 往前 / 往后各看多少天。
            markets: ``us`` / ``cn``。
        """
        self.today = parse_day(today) if today else date.today()
        self._fetch = fetch
        self._hub_cmd = hub_cmd
        self._windows = load_windows(windows_path)
        self.back, self.ahead = int(back), int(ahead)
        self.markets = [str(m).lower() for m in markets]

    # ── 取数：注入优先，其次 DataHub 命令；都没有就只走窗口路并标 degraded
    def _rows(self, market: str) -> tuple:
        start = (self.today - timedelta(days=self.back)).isoformat()
        end = (self.today + timedelta(days=self.ahead)).isoformat()
        if self._fetch is not None:
            try:
                return list(self._fetch(market=market, start=start, end=end) or []), ""
            except Exception as exc:                 # noqa: BLE001 — 取数失败降级
                return [], f"{market} fetch 失败：{type(exc).__name__}: {exc}"
        if self._hub_cmd:
            dataset = f"calendar.earnings_{market}"
            cmd = (self._hub_cmd.replace("{dataset}", dataset)
                   .replace("{start}", start).replace("{end}", end))
            try:
                out = subprocess.run(cmd, shell=True, capture_output=True,
                                     text=True, timeout=90)
                data = json.loads(out.stdout or "{}")
            except Exception as exc:                 # noqa: BLE001
                return [], f"{market} DataHub 查询失败：{type(exc).__name__}: {exc}"
            if not data.get("ok"):
                return [], f"{market} DataHub 无数据：{data.get('error') or data.get('detail') or 'unknown'}"
            cols = data.get("columns") or []
            rows = []
            for vals in data.get("rows") or []:
                rec = dict(zip(cols, vals)) if cols else {}
                if rec:
                    rows.append(rec)
            return rows, ""
        return [], f"{market} 未配置取数（fetch / hub_cmd 都没有）"

    def scan(self) -> Dict[str, Any]:
        """产出 ``{events, meta}``；``events`` 可直接并入 ``--calendar``。"""
        events: List[Dict[str, Any]] = []
        errors: List[str] = []
        counts = {"fact": 0, "window": 0}
        for rule in from_windows(self.today, self._windows, self.back, self.ahead):
            # 窗口规则也要按市场过滤：只看 A 股时不该混进美股财报窗口
            if str(rule.get("market") or "").lower() not in self.markets:
                continue
            events.append(rule)
            counts[KIND_WINDOW] += 1
        for market in self.markets:
            rows, err = self._rows(market)
            if err:
                errors.append(err)
            for row in rows:
                if not row.get("obs_date") and not row.get("date"):
                    continue
                try:
                    ev = _row_event(row, market.upper())
                    parse_day(ev["date"])
                except ValueError:
                    continue
                events.append(ev)
                counts[KIND_FACT] += 1
        # 去重：同一天同代码的具体日期覆盖窗口规则
        merged: Dict[tuple, Dict[str, Any]] = {}
        for ev in sorted(events, key=lambda e: (e.get("date") or "", e.get("kind") != KIND_FACT)):
            key = (ev.get("date"), ev.get("market"), ev.get("symbols") and
                   tuple(ev["symbols"]) or (), ev.get("event"))
            if ev.get("kind") == KIND_FACT:
                merged[key] = ev
            else:
                merged.setdefault(key, ev)
        out = sorted(merged.values(), key=lambda e: (e.get("date") or "", e.get("market") or ""))
        return {
            "events": out,
            "meta": {
                "today": self.today.isoformat(),
                "back": self.back, "ahead": self.ahead,
                "markets": self.markets,
                "counts": counts, "total": len(out),
                "degraded": bool(errors) and counts["fact"] == 0,
                "errors": errors,
                "note": ("事实路（数据源披露日）与窗口路（季节性窗口）已合并；"
                         "窗口只给区间，具体日期以数据源/公告为准"),
            },
        }