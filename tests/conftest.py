"""测试环境：默认关闭模型用量落盘，避免 pytest 污染真实每日账本。"""
from __future__ import annotations

import os

os.environ.setdefault("MULTI_AGENT_USAGE_DISABLE", "1")
