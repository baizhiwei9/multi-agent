"""财报日历多源后备测试：主源空 → 备源接管，全空才返回空。"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from examples.detective_panel import fetch_earnings as F  # noqa: E402


def test_us_falls_back_to_baidu(monkeypatch):
    monkeypatch.setattr(F, "_akshare_fetch", lambda *a, **k: [])
    monkeypatch.setattr(F, "_baidu_rates", lambda first, last, market="US": [
        {"obs_date": "2027-01-28", "symbol": "MSFT", "market": "US",
         "source": "baidu"}])
    rows = F._multi_fetch("us", "2026-12-04", "2027-02-02")
    assert rows and rows[0]["symbol"] == "MSFT"


def test_cn_falls_back_to_eastmoney_when_baidu_empty(monkeypatch):
    monkeypatch.setattr(F, "_akshare_fetch", lambda *a, **k: [])
    monkeypatch.setattr(F, "_baidu_rates", lambda first, last, market="CN": [])
    monkeypatch.setattr(F, "_cn_eastmoney", lambda first, last: [
        {"obs_date": "2026-12-03", "symbol": "600000", "market": "CN",
         "source": "eastmoney"}])
    rows = F._multi_fetch("cn", "2026-12-04", "2027-01-03")
    assert rows and rows[0]["source"] == "eastmoney"


def test_primary_source_wins(monkeypatch):
    monkeypatch.setattr(F, "_akshare_fetch", lambda *a, **k: [
        {"obs_date": "2026-12-10", "symbol": "000001", "market": "CN",
         "source": "cninfo"}])
    monkeypatch.setattr(F, "_baidu_rates",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该走备源")))
    rows = F._multi_fetch("cn", "2026-12-04", "2027-01-03")
    assert rows[0]["source"] == "cninfo"