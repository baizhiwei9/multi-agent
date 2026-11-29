# 新闻采集器接入模板（不依赖 DataHub）

这套框架**默认不依赖任何人的 DataHub**。你有自己的采集器/爬虫/接口，就按这里的
三个模板接进来；没有源也能用 `MockNewsCollector` 把链路跑通。

## 30 秒看清

```bash
# 1) 离线跑通（不联网）
python examples/news_adapters/custom_collector.py --mock

# 2) 用你自己的 JSON 新闻池（爬虫/定时任务的产出）
python examples/news_adapters/custom_collector.py --feed my_news.json

# 3) 当成取数命令塞进 panel（框架零改动）
NEWS_FETCH_CMD="python examples/news_adapters/custom_collector.py --feed my_news.json" \
python trade_agent.py --date 2026-11-27 --keywords "国常会,MSCI"

# 4) 三种接法 + 线程超时的完整演示
python examples/news_adapters/demo_panel_news.py
```

`custom_collector.py` 的 stdout 是 **JSON 数组**，正好是 `NEWS_FETCH_CMD` 要的格式；
加 `--emit collect` 会输出完整的契约字段（调试用）。

## 文件

| 文件 | 用途 |
|---|---|
| `custom_collector.py` | 三种采集器实现 + 线程封装 + CLI |
| `fixtures/news_feed.json` | 样例新闻池（字段名故意混用，演示归一） |
| `demo_panel_news.py` | 直接调用 / 命令式接入 / 线程超时 三个演示 |

## 契约只有一个方法

```python
class MyNewsCollector(NewsCollector):
    name = "my-news"
    source = "my-source"

    def collect(self, params=None):
        return {"events": [...],     # 归一后的事件（title/summary/published/source/url）
                "scanned": 12,       # 扫了多少条
                "deduped": 2,        # 去重掉多少
                "collector": self.name,
                "degraded": False,   # 取不到就 True + reason，events 留空
                "reason": ""}
```

三条硬规矩：**不编造、不判方向（`impact=None`）、去重可复现**。

## 三种常见形态

### 1) 爬虫/定时任务已把结果落成文件

```python
from examples.news_adapters.custom_collector import JsonFileNewsCollector

collector = JsonFileNewsCollector("/data/my_news/pool.json")
out = collector.collect({"hours": 24})
```

`pool.json` 支持裸数组、`{"items": [...]}`、`{"events": [...]}`；字段名兼容
`title/name/headline`、`summary/text/content`、`published/published_at/publish_time/datetime`、
`source/site`、`url/link`（见 `normalize_item`）。

### 2) 你有一个 HTTP 接口

```python
from examples.news_adapters.custom_collector import HttpJsonNewsCollector

collector = HttpJsonNewsCollector("https://your-host/news.json", timeout=10)
```

超时/非 200/JSON 坏了 → `degraded=True`，不会把异常抛进流水线。

### 3) 你的取数是“起一个线程跑一个 task”

框架不用知道你的线程怎么起，只要包一层 `ThreadedFetch`：

```python
from examples.news_adapters.custom_collector import ThreadedNewsCollector

collector = ThreadedNewsCollector(
    fetch=lambda hours: my_client.fetch_news(hours),   # 你的阻塞实现
    timeout=15,
)
out = collector.collect({"hours": 24})
# 线程超时 → degraded=True, reason="取数失败：TimeoutError: 取数线程超时（>15.0s）"
```

`ThreadedFetch` 内部：worker 线程跑 `fetch` → `queue` 回传结果或异常 → 主线程按
`timeout` 等待。**慢任务不会拖死流水线**，也不会留下“看起来成功其实空”的假报告。

## 想嵌进 Python 而不是走命令？

两种都行：

1. **直接调契约**：`MyNewsCollector().collect({...})`，把 `events` 交给下游；
2. **当 fetch 用**：`NewsWatchFramework(fetch=collector.fetch)`，关键词过滤由框架做。

`NewsWatchFramework(fetch=...)` 的 fetch 只要返回 `list[dict]`，你的采集器加一个
`fetch(hours)` 方法即可（模板里都带了）。

## 检查清单

- [ ] `collect()` 返回 `events/scanned/deduped/collector/degraded/reason`；
- [ ] 取不到时 `degraded=True`，`events=[]`，`reason` 写清楚；
- [ ] `impact` 恒为 `None`（方向留给分析师/审计）；
- [ ] 去重键稳定（标题+时间），同一输入两次跑结果一致；
- [ ] 失败不抛异常到流水线（线程/网络/文件都要兜住）；
- [ ] 顶层不 `import data_hub`（需要就延迟导入，或走注入）。
