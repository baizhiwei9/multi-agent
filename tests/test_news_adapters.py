"""第三方新闻采集器模板：契约形状、降级、线程超时、不依赖 DataHub。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "news_adapters" / "fixtures" / "news_feed.json"
SCRIPT = ROOT / "examples" / "news_adapters" / "custom_collector.py"


def test_mock_contract_fields_and_dedupe():
    from examples.news_adapters.custom_collector import MockNewsCollector

    out = MockNewsCollector().collect({"hours": 24})
    for key in ("events", "scanned", "deduped", "collector", "degraded", "reason"):
        assert key in out, f"缺契约字段 {key}"
    assert out["degraded"] is False
    assert out["scanned"] == 4
    assert len(out["events"]) == 3          # 同标题同时间只留一条
    assert out["deduped"] == 1
    ids = [e["event_id"] for e in out["events"]]
    assert len(ids) == len(set(ids))
    # 采集官不判方向
    assert all(e["impact"] is None for e in out["events"])


def test_mock_collect_is_deterministic():
    from examples.news_adapters.custom_collector import MockNewsCollector

    a = MockNewsCollector().collect({})
    b = MockNewsCollector().collect({})
    assert [e["event_id"] for e in a["events"]] == [e["event_id"] for e in b["events"]]


def test_file_collector_normalizes_common_field_names():
    from examples.news_adapters.custom_collector import JsonFileNewsCollector

    out = JsonFileNewsCollector(str(FIXTURE)).collect()
    assert out["degraded"] is False and out["collector"] == "json-file-news"
    assert len(out["events"]) == 3
    first, second = out["events"][0], out["events"][1]
    assert first["published"] == "2026-11-27 20:44:00"   # published_at
    assert second["published"] == "2026-11-27 09:00:00"  # publish_time
    assert second["summary"].startswith("半年度审议")      # text → summary
    assert second["source"] == "样例源"                    # site → source
    assert second["url"].endswith("/news/2")             # link → url


def test_file_collector_missing_file_degrades(tmp_path):
    from examples.news_adapters.custom_collector import JsonFileNewsCollector

    out = JsonFileNewsCollector(str(tmp_path / "nope.json")).collect()
    assert out["degraded"] is True and out["events"] == []
    assert "取数失败" in out["reason"]


def test_http_collector_unreachable_degrades():
    from examples.news_adapters.custom_collector import HttpJsonNewsCollector

    out = HttpJsonNewsCollector("http://127.0.0.1:1/news.json", timeout=0.5).collect()
    assert out["degraded"] is True and out["events"] == []
    assert "取数失败" in out["reason"]


def test_threaded_collector_times_out_fast():
    from examples.news_adapters.custom_collector import ThreadedNewsCollector

    def slow(hours):
        time.sleep(2)
        return [{"title": "太慢了"}]

    started = time.monotonic()
    out = ThreadedNewsCollector(slow, timeout=0.2).collect({"hours": 1})
    elapsed = time.monotonic() - started
    assert out["degraded"] is True and out["events"] == []
    assert "超时" in out["reason"]
    assert elapsed < 1.5, "超时必须立刻降级，不能等慢任务跑完"


def test_threaded_collector_surfaces_exception_as_degraded():
    from examples.news_adapters.custom_collector import ThreadedNewsCollector

    def boom(hours):
        raise RuntimeError("上游挂了")

    out = ThreadedNewsCollector(boom, timeout=2).collect({})
    assert out["degraded"] is True
    assert "上游挂了" in out["reason"]


def test_threaded_collector_success_path():
    from examples.news_adapters.custom_collector import MockNewsCollector, ThreadedNewsCollector

    out = ThreadedNewsCollector(MockNewsCollector().fetch, timeout=5).collect({})
    assert out["degraded"] is False and len(out["events"]) == 3


def test_cli_emits_json_array_for_news_fetch_cmd():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--feed", str(FIXTURE)],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert isinstance(data, list) and len(data) == 3
    assert {"title", "summary", "published", "source", "url"} <= set(data[0])


def test_cli_degrades_with_nonzero_exit(tmp_path):
    proc = subprocess.run([sys.executable, str(SCRIPT), "--feed", str(tmp_path / "nope.json")],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1
    assert "degraded" in proc.stderr


def test_adapters_do_not_import_datahub():
    code = ("import sys\n"
            "import examples.news_adapters.custom_collector\n"
            "import examples.detective_panel.project\n"
            "print('data_hub' in sys.modules)")
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"
