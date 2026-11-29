"""默认新闻框架不依赖 DataHub：import 不加载 data_hub，未注入 fetch 只降级。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(code: str) -> str:
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_news_package_and_trade_agent_do_not_import_datahub():
    code = ("import sys, multi_agent.frameworks.news, trade_agent; "
            "print('loaded=' + str('data_hub' in sys.modules))")
    assert _run(code) == "loaded=False"


def test_datahub_collector_without_fetch_degrades_not_raises():
    from multi_agent.frameworks.news import DataHubNewsCollector

    out = DataHubNewsCollector().collect({"hours": 1})
    assert out["degraded"] is True and out["events"] == []
    assert "未注入 DataHub 取数函数" in out["reason"]


def test_custom_collector_is_the_extension_point():
    from multi_agent.frameworks.news import NewsCollector

    class MyNews(NewsCollector):
        name = "my-news"

        def collect(self, params=None):
            return {"events": [{"title": "x"}], "scanned": 1,
                    "degraded": False, "collector": self.name}

    out = MyNews().collect({"hours": 1})
    assert out["events"] and out["collector"] == "my-news"
