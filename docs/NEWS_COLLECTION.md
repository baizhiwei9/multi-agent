# 新闻采集：默认零依赖，DataHub 只在子类里接

适用：`multi_agent/frameworks/news/`、`examples/detective_panel/`、`trade_agent.py`。

## 1. 默认框架不依赖 DataHub

核心新闻框架只定义一个契约和几个可替换实现，**不在 import 时加载 `data_hub`**：

```bash
python -c "import sys, multi_agent.frameworks.news, trade_agent; \
           print('data_hub' in sys.modules)"     # → False
```

默认链路用公开源，不读工作区外的私有库：

| 链路 | 取数 | 依赖 |
|---|---|---|
| `trade_agent.py`（panel） | `EventScout`：东财/新浪/腾讯/CNBC/MarketWatch + 央视 | 只依赖 `urllib`（标准库） |
| `run_topic.py` / `run_once.py` | `fetch_news.py`：新浪 7x24 + 央视 | 只依赖 `urllib`；央视可选 `akshare` |
| `examples/detective_panel/project.py` | 注入 `search/*` / `NEWS_FETCH_CMD` / `NEWS_FEED_FILE` / 粘贴正文 | 无额外包 |

`multi_agent/integrations/data_feed.py`、`stock_dashboard.py` 是**可选集成**：只有调用
`data/*` 能力且显式配置 `DATAHUB_ROOT` / `DATAHUB_PATH` 时才碰 DataHub；没配就明确
报“不可用”，不静默补数，也不影响 panel 默认链路。

## 2. 契约：只实现 `collect()`

```python
from multi_agent.frameworks.news import NewsCollector

class MyNewsCollector(NewsCollector):
    name = "my-news"
    source = "my-source"

    def collect(self, params=None):
        return {
            "events": [{"title": "...", "summary": "...", "published": "...",
                        "source": "...", "url": "..."}],
            "scanned": 1,          # 扫了多少
            "deduped": 0,          # 去重了多少
            "collector": self.name,
            "degraded": False,     # 取不到就 True + reason，不要造事件
            "reason": "",
        }
```

三条硬规矩（与 `docs/SPEC-NEWS-CHAIN.md` 一致）：

1. **不编造**：没数据就 `degraded=True` + `reason`，`events=[]`；
2. **采集不判方向**：`impact` 恒为 `None`，方向留给 assess/分析师；
3. **去重可复现**：同一输入两次跑，条数与顺序一致。

## 3. 接 DataHub：在子类里注入，不进核心包

DataHub 的 `futures_news` 不是核心依赖。需要它的项目在自己的仓里写一个子类
（或直接复用 `DataHubNewsCollector` 并注入 `fetch`）：

```python
# 你的私有仓 / 业务子类里；核心包不 import data_hub
from multi_agent.frameworks.news import DataHubNewsCollector

class MyFuturesNews(DataHubNewsCollector):
    def __init__(self, hub_client):
        super().__init__(fetch=lambda hours: hub_client.futures_news(hours=hours),
                         commodities=["铜", "铝", "螺纹钢"])
```

`DataHubNewsCollector()` 不注入 `fetch` 时**不报错**，返回：

```json
{"events": [], "scanned": 0, "degraded": true,
 "reason": "未注入 DataHub 取数函数（fetch=...）；在有 DataHub 的机器上注册 DataHubNewsCollector(fetch=...) 即可"}
```

这样默认部署不会因为没装 `datahub-multi-tier` 而起不来；要用的人显式注入。

## 4. TradeAgent 怎么用（不 import DataHub）

`trade_agent.py` 本身不接 DataHub，它把“取数”留在命令边界：

```bash
# 默认：内置 fetch_news / EventScout，零私有依赖
python trade_agent.py --date 2026-11-27 --keywords "国常会,MSCI"

# 你的 DataHub 取数：stdout 回 JSON 数组或 {"items": [...]}
NEWS_FETCH_CMD="/path/to/your/datahub_news.py --hours 30" \
python trade_agent.py --date 2026-11-27 --keywords "国常会,MSCI"
```

如果确实要在 Python 里继承，让**业务子类**持有 DataHub client，再把
`collect()` 的结果交给框架；核心 `multi_agent/frameworks/news/` 不出现
`import data_hub`。检查命令：

```bash
grep -rn "import data_hub\|from data_hub" multi_agent/frameworks/news/ \
  | grep -v "未注入\|可选"     # 应为空
```

## 5. 接新源的检查清单

- [ ] `collect()` 返回 `events/scanned/deduped/collector/degraded/reason`；
- [ ] 取不到时 `degraded=True`，不返回伪造事件；
- [ ] `impact` 不判方向；
- [ ] 去重键稳定（标题+时间）；
- [ ] 不在核心包顶层 `import data_hub` / `akshare`（需要就延迟导入）；
- [ ] 子类/命令失败时，默认链路仍能启动并给出明确原因。

## 6. 第三方使用者：没有 DataHub 怎么接

框架是要发给别人的，**别人没有你的 DataHub**。所以默认链路只认契约，不认实现；
DataHub 只是若干可选实现里的一个。可直接复制的模板在
[`examples/news_adapters/`](../examples/news_adapters/)（含可跑 demo 与测试）。

### 6.1 三种最小实现

| 你的现状 | 用哪个 | 怎么塞进去 |
|---|---|---|
| 爬虫/定时任务已落成 JSON | `JsonFileNewsCollector(path)` | `NEWS_FETCH_CMD="python examples/news_adapters/custom_collector.py --feed my.json"` |
| 有 HTTP 接口返回 JSON | `HttpJsonNewsCollector(url)` | 同上（`--url`），或嵌进自己的 Python |
| 暂时没有任何源 | `MockNewsCollector()` / `NullNewsCollector()` | 离线跑通链路，不伪造结论 |

### 6.2 取数是“起线程跑 task”的形态

不需要改框架，只要包一层 `ThreadedFetch`：

```python
from examples.news_adapters.custom_collector import ThreadedNewsCollector

collector = ThreadedNewsCollector(lambda hours: my_client.fetch_news(hours), timeout=15)
out = collector.collect({"hours": 24})   # 超时 → degraded=True，流水线照常走
```

`ThreadedFetch` = worker 线程执行 fetch → `queue` 回传结果/异常 → 主线程按 timeout
等待；慢任务不会拖死流水线，也不会产出“看起来成功其实空”的假报告。若你的采集器
本来就是 async，用 `asyncio.run()` 在 fetch 里跑一层即可，契约不变。

### 6.3 归一化：不同源的字段名不用统一改

`normalize_item()` 兼容 `title/name/headline`、`summary/text/content`、
`published/published_at/publish_time/datetime`、`source/site`、`url/link`；
去重键是 `title + published` 的哈希，同一输入两次跑结果一致。

### 6.4 验收

```bash
python examples/news_adapters/demo_panel_news.py      # 三节演示，全程不联网
pytest tests/test_news_adapters.py -q                 # 11 条：契约/降级/线程超时/不加载 data_hub
```
