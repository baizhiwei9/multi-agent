#!/usr/bin/env python3
"""密钥扫描 CLI（实现已移入 multi_agent.secret_scan，随 wheel 一起发布）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from multi_agent.secret_scan import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
