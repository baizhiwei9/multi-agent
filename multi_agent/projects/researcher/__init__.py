"""研究员应用：目标编译 + 树搜索。

分层：**应用是应用，框架是框架**。

- 框架层（`multi_agent/frameworks`、`plan_graph`、`guard`）管两件事：编排与闸门。
  闸门包括目标契约（`contract`：别把对象当目标）、假设证伪（`hypothesis`：
  别把没否证的当结论）、收口（`closure`）。这些是**规范**，任何应用都该守——
  包括只做多轮对话的 debate。
- 本应用管「怎么思考」：把一句话目标编译成可比较的数（`objective`）、派生候选并
  树式加深（`exploration`）、在计划空间探索（`plan_search`）。

debate 不需要思考，它不该背一棵树；所以树在这里，不 import 就没有负担。
"""
from __future__ import annotations

from . import exploration, objective, plan_search

__all__ = ["exploration", "objective", "plan_search"]