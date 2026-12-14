"""分层边界：core 不带新闻判据，加载新闻框架才注入。

用户口径（r17）：通用框架里跑游戏类任务，不该挂着新闻引用、通稿核对这些
判据；它们属于新闻（文本论证）技能，加载才生效。这里用子进程各起一次，
避免同进程里别的测试已经把新闻包 import 进来。
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
NEWS_CHECKS = {"source_url_required", "freshness_window", "fact_inference_split",
               "citation_tier", "event_date_consistency", "source_level",
               "full_text_required", "full_text_verbatim", "min_citations"}

CORE_ONLY = """
import importlib.util, json
from multi_agent.integrations import plan_accept as pa, plan_profiles as pp
print(json.dumps({
    "checks": sorted(pa.CHECKS),
    "profiles": pp.names(),
    "core_fulltext_present": importlib.util.find_spec("multi_agent.integrations.fulltext") is not None,
}))
"""

WITH_NEWS = """
import json
import multi_agent.frameworks.news  # noqa: F401
from multi_agent.integrations import plan_accept as pa, plan_profiles as pp
print(json.dumps({"checks": sorted(pa.CHECKS), "profiles": pp.names()}))
"""


def _run(code: str) -> dict:
    p = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr[-1000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_core_ships_without_news_checks():
    out = _run(CORE_ONLY)
    assert not (set(out["checks"]) & NEWS_CHECKS), sorted(set(out["checks"]) & NEWS_CHECKS)
    assert "debate" not in out["profiles"] and "policy_meeting" not in out["profiles"]
    # core 里不再有取文/比对模块（它属新闻框架）
    assert out["core_fulltext_present"] is False
    # 通用判据仍在（游戏/选股/产业链都靠它们）
    assert {"fields_contract", "identity", "tradable", "rank_complete"} <= set(out["checks"])


def test_loading_news_injects_checks_and_profiles():
    out = _run(WITH_NEWS)
    assert NEWS_CHECKS <= set(out["checks"])
    assert {"debate", "policy_meeting"} <= set(out["profiles"])


def test_debate_entry_pulls_in_news_layer():
    """辩论入口自己会把新闻层带进来：声明 debate 口径的项目不会静默落 default。"""
    code = """
import json
from multi_agent.integrations import debate  # noqa: F401
from multi_agent.integrations import plan_profiles as pp
print(json.dumps({"profiles": pp.names()}))
"""
    out = _run(code)
    assert {"debate", "policy_meeting"} <= set(out["profiles"])
