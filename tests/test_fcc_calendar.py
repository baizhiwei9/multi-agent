"""FCC 会议规则与光模块事件日历：规则只做窗口、日历只放事实。

这两份东西的分工不能混：
- rules.json 里的 `fcc_open_meeting` 是**推断**（第 4 个周四），FCC 真实会议日期不规则，
  所以它必须带 basis 与 verify，且不能被当成准确日期；
- `examples/detective_panel/calendar_*.json` 是**事实**（官方日程 / 已发生事件），
  只允许出现真实日期，且不得重复。
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from multi_agent.frameworks.events import EventOfficer

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "config" / "events" / "rules.json"
EXAMPLES = ROOT / "examples" / "detective_panel"
CALENDARS = [
    EXAMPLES / "calendar_fcc_meetings.json",
    EXAMPLES / "calendar_optical_fcc.json",
]


def _rules():
    return json.loads(RULES.read_text(encoding="utf-8"))["rules"]


def test_fcc_rule_is_inferred_and_carries_verify():
    rule = next(r for r in _rules() if r["id"] == "fcc_open_meeting")
    assert rule["kind"] == "inferred"
    assert rule.get("verify"), "推断规则没有核法，事件官会丢弃它"
    assert "不规则" in rule["basis"], "basis 必须写明这是窗口、不是准确日期"


def test_fcc_rule_fires_as_window_with_verify():
    out = EventOfficer(today="2026-12-06", horizon_days=30, rules=_rules()).scan()
    hits = [e for e in out["events"] if e.get("source") == "rule:fcc_open_meeting"]
    assert len(hits) == 1
    ev = hits[0]
    assert ev["date"] == "2026-12-24"          # 2026-12 的第 4 个周四
    assert ev["kind"] == "inferred" and ev["verify"]


def test_calendars_are_facts_with_iso_dates_and_no_duplicates():
    for path in CALENDARS:
        assert path.is_file(), f"缺日历文件：{path}"
        events = json.loads(path.read_text(encoding="utf-8"))["events"]
        assert events, f"{path.name} 是空的"
        seen = set()
        for item in events:
            assert item.get("date") and item.get("event")
            date.fromisoformat(item["date"])            # 日期必须合法
            assert item.get("note"), "事实条目要写来源口径"
            key = (item["date"], item["event"])
            assert key not in seen, f"{path.name} 出现重复条目：{key}"
            seen.add(key)