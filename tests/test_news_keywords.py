"""宏观数据关键词的「必须当天公布」过滤（`same_day`）与配套门槛。

用户口径（2026-11-30）：GDP/CPI/PPI/M2 这些词天天出现在复盘与旧闻里，
放进关键词表时必须卡发布时间——只有**当天公布**的才算命中；同时挡住
境外数据（韩国/土耳其…）、纯字母串误命中（PMI 命中 PMIxxx）这类假阳性。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from multi_agent.frameworks.keywords import (KeywordSet, is_same_day,  # noqa: E402
                                             published_day)
from multi_agent.frameworks.news import NewsWatchFramework             # noqa: E402


def _kwset(groups):
    return KeywordSet.from_dict({"name": "test", "groups": groups})


def _group(name="macro_data", words=None, same_day=True):
    return {"group": name, "keywords": words or ["CPI", "M2"],
            "level": "warn", "mode": "program", "same_day": same_day,
            "target": {"capability": "news", "action": "collect"}}


def test_published_day_normalize():
    assert published_day("2026-11-28 09:30:00") == "2026-11-28"
    assert published_day("2026/11/28") == "2026-11-28"
    assert published_day("") == ""
    assert published_day("昨天") == ""          # 认不出就不猜


def test_same_day_semantics():
    assert is_same_day("2026-11-28 09:30:00", "2026-11-28") is True
    assert is_same_day("2026-11-27 20:00:00", "2026-11-28") is False
    assert is_same_day("", "2026-11-28") is None   # 无法判定


def test_group_field_roundtrip():
    g = _kwset([_group()]).groups[0]
    assert g.same_day is True
    assert g.to_dict()["same_day"] is True
    assert _kwset([_group(same_day=False)]).groups[0].same_day is False


def test_require_exclude_and_ascii_bound():
    """上下文门槛 + 排除词 + 纯 ASCII 词边界，挡住实时新闻里的假阳性。"""
    kw = _kwset([{"group": "macro_data", "keywords": ["GDP", "PMI"],
                  "require": ["同比", "公布", "环比"], "exclude": ["韩国"],
                  "same_day": True}])
    assert kw.match("国家统计局：三季度GDP同比增长4.8%")[0]["keyword"] == "gdp"
    assert kw.match("11月PMI为49.8，环比下降0.1个百分点")[0]["keyword"] == "pmi"
    assert kw.match("韩国2025年研发支出占GDP比重上升") == []       # 境外数据
    assert kw.match("DeepMind 推出 PMIxxx 工具") == []             # 词边界
    assert kw.match("三季度GDP增长4.8%") == []                     # 无上下文门槛


def test_config_has_macro_data_same_day():
    data = json.loads((ROOT / "config/keywords/news.json").read_text(encoding="utf-8"))
    macro = [g for g in data["groups"] if g["group"] == "macro_data"][0]
    assert macro["same_day"] is True
    for word in ("GDP", "CPI", "PPI", "M2", "M1", "社融", "PMI"):
        assert word in macro["keywords"]
    assert macro.get("exclude") and macro.get("require")


def test_framework_drops_old_macro_news():
    """同一组里：当天公布留；旧闻丢；无时间戳也算「无法证明当天」丢。"""
    fw = NewsWatchFramework(keyword_set=_kwset([_group()]))
    items = [
        {"title": "10月CPI同比上涨0.2%", "published_at": "2026-11-28 09:30:00"},
        {"title": "复盘：9月CPI公布后市场怎么走", "published_at": "2026-11-27 18:00:00"},
        {"title": "央行：M2余额同比增长8%", "summary": "无时间戳的转发"},
    ]
    out = fw.collect({"items": items, "today": "2026-11-28"})
    assert [e["title"] for e in out["events"]] == ["10月CPI同比上涨0.2%"]
    assert out["same_day_dropped"] == 2
    assert out["today"] == "2026-11-28"
    whys = [s["why"] for s in out["stale"]]
    assert any("不是 2026-11-28" in w for w in whys)
    assert any("无发布时间" in w for w in whys)


def test_non_same_day_group_keeps_old_news():
    """政策组不卡日期：昨天的国常会仍然算命中。"""
    fw = NewsWatchFramework(keyword_set=_kwset([_group("policy", ["国常会"], False)]))
    out = fw.collect({"items": [
        {"title": "国常会研究资本市场", "published_at": "2026-11-27 19:00:00"}],
        "today": "2026-11-28"})
    assert len(out["events"]) == 1
    assert out["same_day_dropped"] == 0


def test_panel_news_same_day_filter():
    """panel-news：用户词命中不卡日期，只命中宏观组时必须是当天。"""
    from examples.detective_panel.project import NewsSearcher

    kwset = _kwset([_group("macro_data", ["CPI"], True),
                    _group("policy", ["国常会"], False)])
    s = NewsSearcher(limit=10)
    stale = []
    kept = s._filter_grouped(
        [{"title": "CPI 今日公布", "published_at": "2026-11-28 09:30:00"},
         {"title": "CPI 旧闻回顾", "published_at": "2026-11-20 09:30:00"},
         {"title": "国常会定调", "published_at": "2026-11-20 07:00:00"}],
        ["国常会"], kwset, "2026-11-28", stale)
    assert [x["title"] for x in kept] == ["CPI 今日公布", "国常会定调"]
    assert len(stale) == 1
    assert "不是 2026-11-28" in stale[0]["why"]


def test_panel_news_reads_config_words(tmp_path):
    """panel-news 从 news.json 拿到关键词表（用 KeywordSet，与框架层同口径）。"""
    from examples.detective_panel.project import NewsSearcher

    cfg = tmp_path / "news.json"
    cfg.write_text(json.dumps({"groups": [
        {"group": "macro_data", "keywords": ["GDP", "M2"], "same_day": True},
        {"group": "policy", "keywords": ["国常会"], "same_day": False},
    ]}, ensure_ascii=False), encoding="utf-8")
    kwset, day, src = NewsSearcher()._same_day_spec(
        {"keyword_config": str(cfg), "today": "2026-11-28"})
    assert kwset is not None
    assert [g.group for g in kwset.groups] == ["macro_data", "policy"]
    assert [g for g in kwset.groups if g.same_day][0].keywords == ["GDP", "M2"]
    assert day == "2026-11-28"
    assert src == str(cfg)

    off, _, note = NewsSearcher()._same_day_spec({"same_day": False})
    assert off is None and "disabled" in note