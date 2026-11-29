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
