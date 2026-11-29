"""演示：把"自己的新闻采集器"接进框架，全程不碰 DataHub。

三种接法各跑一遍：

1. 直接调 `collect()` —— 嵌入自己的 Python 代码时用；
2. 经 `NEWS_FETCH_CMD` 式命令 —— 不改框架一行代码，panel 直接消费；
3. 线程封装 —— 你自己的取数是"起线程跑 task"时，超时/异常自动降级。

跑法（仓库根目录）：

    python examples/news_adapters/demo_panel_news.py

三节都只读本地样例数据，不联网、不 import data_hub。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from examples.detective_panel.project import NewsSearcher  # noqa: E402
from examples.news_adapters.custom_collector import (  # noqa: E402
    MockNewsCollector, ThreadedNewsCollector)

HERE = Path(__file__).resolve().parent


def step1_collect_directly() -> None:
    print("① 直接 collect()：契约字段一眼看清")
    out = MockNewsCollector().collect({"hours": 24})
    print(f"   collector={out['collector']} scanned={out['scanned']} "
          f"deduped={out['deduped']} events={len(out['events'])} "
          f"degraded={out['degraded']}")
    for ev in out["events"]:
        print(f"   - [{ev['event_id']}] {ev['title'][:40]}")
    print()


def step2_panel_via_cmd() -> None:
    print("② 塞进 panel：命令式取数（等价于 NEWS_FETCH_CMD），框架零改动")
    cmd = f'{sys.executable} {HERE / "custom_collector.py"} --feed {HERE / "fixtures" / "news_feed.json"}'
    searcher = NewsSearcher(client=None)
    out = searcher.collect({"keywords": "国常会,MSCI,PMI", "cmd": cmd, "via": False})
    print(f"   source={out.get('source')} scanned={out.get('scanned')} "
          f"kept={out.get('kept')} degraded={out.get('degraded')}")
    for ev in out["events"]:
        print(f"   - {ev['title'][:46]}")
    print()


def step3_thread_with_timeout() -> None:
    print("③ 线程封装：取数跑在 worker 线程里，超时即降级（不卡死主流程）")

    def slow_fetch(hours: float):          # 模拟一个很慢的采集器（3s）
        time.sleep(3)
        return [{"title": "慢采集器的结果"}]

    out = ThreadedNewsCollector(slow_fetch, timeout=0.5).collect({"hours": 24})
    print(f"   degraded={out['degraded']} reason={out['reason']}")

    def fast_fetch(hours: float):          # 正常情况
        return MockNewsCollector().fetch(hours)

    ok = ThreadedNewsCollector(fast_fetch, timeout=5).collect({"hours": 24})
    print(f"   正常：degraded={ok['degraded']} events={len(ok['events'])}")
    print()


def main() -> int:
    print(f"DataHub 是否被加载：{'data_hub' in sys.modules}\n")
    step1_collect_directly()
    step2_panel_via_cmd()
    step3_thread_with_timeout()
    print(f"跑完：DataHub 仍未加载（{'data_hub' in sys.modules}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
