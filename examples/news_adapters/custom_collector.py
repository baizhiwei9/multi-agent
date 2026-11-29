"""第三方新闻采集器模板：不依赖 DataHub 的三种接法 + 线程取数封装。

给"拿到这套框架、但没有我的 DataHub"的人用。核心包只认一个契约：

    collect(params) -> {"events": [...], "scanned": int, "deduped": int,
                        "collector": str, "degraded": bool, "reason": str}

三种最小实现（都在本文件里，复制走改两行就能用）：

1. `MockNewsCollector`      —— 离线样例：证明链路能跑，不碰任何外部源；
2. `JsonFileNewsCollector`  —— 你已有的爬虫/定时任务把结果落成 JSON 文件；
3. `HttpJsonNewsCollector`  —— 你有一个 HTTP 接口，返回 `[{title, summary, ...}]`；
另外 `ThreadedNewsCollector` + `ThreadedFetch` —— 你的取数是"起一个线程跑一个
task、跑完再往下走"的形态时，用它包一层，超时/异常都会变成 `degraded=True`。

用法（输出 JSON 数组，正好给 `NEWS_FETCH_CMD` 用）：

    python examples/news_adapters/custom_collector.py --mock
    python examples/news_adapters/custom_collector.py --feed my_news.json
    python examples/news_adapters/custom_collector.py --url https://example.com/news.json

    NEWS_FETCH_CMD="python examples/news_adapters/custom_collector.py --feed my_news.json" \
    python trade_agent.py --date 2026-11-27 --keywords "国常会,MSCI"

加 `--emit collect` 输出完整 `collect()` 结果（调试契约字段用）。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional

# 脚本直接跑时把仓库根目录放进 sys.path；复制到别人的仓里可以删掉这段
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from multi_agent.frameworks.news import NewsCollector  # noqa: E402

#: 字段归一：不同源字段名不一样，进来先收敛成一套
_TITLE_KEYS = ("title", "name", "headline")
_TEXT_KEYS = ("summary", "text", "content", "digest")
_TIME_KEYS = ("published", "published_at", "publish_time", "datetime", "time")


def normalize_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """把任意来源的一条新闻收敛成契约形状；没标题的返回空 dict（由调用方丢弃）。"""
    title = ""
    for k in _TITLE_KEYS:
        title = str(item.get(k) or "").strip()
        if title:
            break
    if not title:
        return {}
    text = ""
    for k in _TEXT_KEYS:
        text = str(item.get(k) or "").strip()
        if text:
            break
    published = None
    for k in _TIME_KEYS:
        if item.get(k):
            published = item.get(k)
            break
    return {
        "title": title,
        "summary": text,
        "published": published,
        "source": item.get("source") or item.get("site"),
        "url": item.get("url") or item.get("link"),
        # 采集官不判方向，方向留给 assess / 分析师
        "impact": None,
    }


def _payload_items(payload: Any) -> List[Dict[str, Any]]:
    """兼容三种常见回包：裸数组、`{"items": [...]}`、`{"events": [...]}`。"""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("items", "events", "data", "result"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                return _payload_items(val)
    return []


class _Base(NewsCollector):
    """三个实现共用的收尾：归一 + 去重 + 截断 + 契约字段。"""

    def _finish(self, raw: Iterable[Dict[str, Any]], source: str) -> Dict[str, Any]:
        events: List[Dict[str, Any]] = []
        seen = set()
        scanned = 0
        for item in raw:
            scanned += 1
            norm = normalize_item(item)
            if not norm:
                continue
            eid = self.event_id(norm["title"], str(norm.get("published") or ""))
            if eid in seen:
                continue
            seen.add(eid)
            events.append({"event_id": eid, **norm})
        events = self.cap_events(events)
        return {
            "events": events,
            "scanned": scanned,
            "deduped": scanned - len(events),
            "collector": self.name,
            "source": source,
            "degraded": False,
            "reason": "",
        }

    def _fail(self, source: str, err: BaseException) -> Dict[str, Any]:
        return {
            "events": [],
            "scanned": 0,
            "deduped": 0,
            "collector": self.name,
            "source": source,
            "degraded": True,
            "reason": f"取数失败：{type(err).__name__}: {err}",
        }


# ── 1. 离线样例：没有新闻源时用它把链路跑通（也当作 DataHub 失效时的替身）─────
class MockNewsCollector(_Base):
    name = "mock-news"
    description = "离线样例：固定几条新闻，不访问网络"
    source = "mock"

    def __init__(self, items: Optional[List[Dict[str, Any]]] = None) -> None:
        self._items = items

    def fetch(self, hours: float = 24) -> List[Dict[str, Any]]:
        """给 `NewsWatchFramework(fetch=...)` 用的原始条目形状。"""
        return list(self._items or _DEFAULT_ITEMS)

    def collect(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._finish(self.fetch(float((params or {}).get("hours") or 24)), self.source)


# ── 2. 文件：你的爬虫/定时任务已经把结果写成 JSON ────────────────────────────
class JsonFileNewsCollector(_Base):
    name = "json-file-news"
    description = "读本地 JSON 新闻池（裸数组或 {\"items\": [...]}）"
    source = "file"

    def __init__(self, path: str) -> None:
        self.path = path

    def fetch(self, hours: float = 24) -> List[Dict[str, Any]]:
        with open(self.path, "r", encoding="utf-8") as fh:
            return _payload_items(json.load(fh))

    def collect(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            return self._finish(self.fetch(float((params or {}).get("hours") or 24)),
                                f"file:{self.path}")
        except (OSError, ValueError) as err:
            return self._fail(f"file:{self.path}", err)


# ── 3. HTTP：你有一个返回 JSON 的新闻接口 ────────────────────────────────────
class HttpJsonNewsCollector(_Base):
    name = "http-json-news"
    description = "GET 一个返回 JSON 的新闻接口"
    source = "http"

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        self.url = url
        self.timeout = float(timeout)

    def fetch(self, hours: float = 24) -> List[Dict[str, Any]]:
        req = urllib.request.Request(self.url, headers={"User-Agent": "multi-agent-news/1.0"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return _payload_items(json.loads(resp.read().decode("utf-8")))

    def collect(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            return self._finish(self.fetch(float((params or {}).get("hours") or 24)),
                                f"http:{self.url}")
        except Exception as err:  # noqa: BLE001 - 网络失败统一降级
            return self._fail(f"http:{self.url}", err)


# ── 线程封装：你的取数是"起线程跑 task，跑完再往下走" ────────────────────────
class ThreadedFetch:
    """把 `fetch(hours) -> list` 丢进工作线程，带超时；异常原样抛回调用线程。

    典型用法：你已有的采集器是一个线程/task（阻塞 IO、多站点抓取），
    直接 `ThreadedFetch(your_client.futures_news, timeout=20)` 就能接进来。
    """

    def __init__(self, fn: Callable[[float], List[Dict[str, Any]]],
                 timeout: float = 15.0) -> None:
        self.fn = fn
        self.timeout = float(timeout)

    def __call__(self, hours: float = 24) -> List[Dict[str, Any]]:
        box: "queue.Queue[Any]" = queue.Queue(maxsize=1)

        def task() -> None:
            try:
                box.put((True, self.fn(hours)))
            except BaseException as err:  # noqa: BLE001 - 交给调用线程处理
                box.put((False, err))

        worker = threading.Thread(target=task, name="news-fetch", daemon=True)
        worker.start()
        try:
            ok, value = box.get(timeout=self.timeout)
        except queue.Empty:
            raise TimeoutError(f"取数线程超时（>{self.timeout:.1f}s）") from None
        if not ok:
            raise value
        return list(value)


class ThreadedNewsCollector(_Base):
    name = "threaded-news"
    description = "任意 fetch 放进线程跑，超时/异常降级"
    source = "thread"

    def __init__(self, fetch: Callable[[float], List[Dict[str, Any]]],
                 timeout: float = 15.0) -> None:
        self._fetch = ThreadedFetch(fetch, timeout=timeout)
        self.timeout = float(timeout)

    def fetch(self, hours: float = 24) -> List[Dict[str, Any]]:
        return self._fetch(hours)

    def collect(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            return self._finish(self.fetch(float((params or {}).get("hours") or 24)),
                                f"thread(timeout={self.timeout:g}s)")
        except Exception as err:  # noqa: BLE001 - 线程内异常也走降级
            return self._fail(f"thread(timeout={self.timeout:g}s)", err)


_DEFAULT_ITEMS: List[Dict[str, Any]] = [
    {"title": "国常会首次在新闻稿中提及“国家队”，提出加力发挥稳市作用",
     "summary": "国务院常务会议部署资本市场稳市机制，要求加力发挥国家队稳市作用。",
     "published": "2026-11-27 20:44:00", "source": "样例源", "url": "https://example.com/a"},
    {"title": "MSCI 半年度指数审议将于 11 月 30 日收盘后实施",
     "summary": "半年度审议调整幅度较大，收盘实施、次日生效，需以官方公告为准。",
     "published": "2026-11-27 09:00:00", "source": "样例源", "url": "https://example.com/b"},
    {"title": "国家统计局：11 月官方制造业 PMI 将于月末公布",
     "summary": "通常当月最后一天 09:30 发布，遇节假日提前。",
     "published": "2026-11-27 10:00:00", "source": "样例源", "url": "https://example.com/c"},
    {"title": "国常会首次在新闻稿中提及“国家队”，提出加力发挥稳市作用",
     "summary": "重复条目：演示去重（同标题同时间只留一条）。",
     "published": "2026-11-27 20:44:00", "source": "样例源", "url": "https://example.com/a"},
]


def _build(args: argparse.Namespace) -> NewsCollector:
    if args.feed:
        return JsonFileNewsCollector(args.feed)
    if args.url:
        return HttpJsonNewsCollector(args.url, timeout=args.timeout)
    if args.mock:
        return MockNewsCollector()
    raise SystemExit("请给 --mock / --feed / --url 之一")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="第三方新闻采集器模板（不依赖 DataHub）")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--mock", action="store_true", help="离线样例数据")
    src.add_argument("--feed", metavar="JSON", help="本地 JSON 新闻池")
    src.add_argument("--url", metavar="URL", help="返回 JSON 的新闻接口")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--emit", choices=("items", "collect"), default="items",
                    help="items=JSON 数组（NEWS_FETCH_CMD 用）；collect=完整契约字段")
    args = ap.parse_args(argv)

    out = _build(args).collect({"hours": args.hours})
    if args.emit == "collect":
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out["events"], ensure_ascii=False))
    if out["degraded"]:
        print(f"[news] degraded: {out['reason']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
