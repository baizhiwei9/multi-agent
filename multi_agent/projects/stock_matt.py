"""兼容旧导入路径：项目已移到 `multi_agent/projects/trade/stock_matt.py`。

外部接入层（如仓库内 `stocks_matt_report/hub_entry.py`）仍按
`multi_agent.projects.stock_matt` 导入，升级框架后会直接 ImportError。
这里只做转发，不复制实现——新代码请走 `multi_agent.projects.trade.stock_matt`。

与 `projects/futures_balance.py` 是同一个模式：那次补了期货的兼容层，
漏了股票的，导致 `stocks_matt_report` 在新框架上 import 即失败。
"""
from __future__ import annotations

from .trade.stock_matt import (  # noqa: F401  (re-export)
    MATT_PIPELINE,
    StockMattProject,
)

__all__ = ["MATT_PIPELINE", "StockMattProject"]
