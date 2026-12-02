"""三档模型配置 + 成本核算 + usage 归一的回归。

为什么要有：档位是「省钱」的唯一杠杆，配错了不报错、只是悄悄贵/悄悄不准；
成本表算错则所有省钱的判断都是假账。所以把口径钉在测试里。
"""
from __future__ import annotations

import json
from pathlib import Path

from multi_agent.integrations import llm as L
from examples.detective_panel import bond_agent
from examples.detective_panel.project import NewsSearcher


def test_three_tiers_point_to_expected_models(monkeypatch):
    monkeypatch.setenv("LLM_URL", "https://api.siliconflow.cn/v1")
    fast = L.profile_config("detective_fast")
    deep = L.profile_config("detective_deep")
    judge = L.profile_config("judge_pro")
    assert fast["url"].startswith("https://api.siliconflow.cn")   # 端点由 env 给，不写仓库
    assert fast["model"] == "THUDM/GLM-4-9B-0414"          # 免费档：只做判别/归并
    assert deep["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"   # 判断/论证
    assert judge["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"  # 裁决，不降档


def test_endpoint_not_hardcoded_in_repo():
    """端点写进仓库默认值会让「未配置」路径失效（CI 里变 401 Token invalid）。

    唯一例外是 `debate`：它有意跨到 DeepSeek 官方端点（url/token 都写在自己这一档），
    其余档必须留空、由 `LLM_URL` 决定；这里把这个例外写进断言，防止别处再顺手写死。
    """
    raw = Path("config/llm.json").read_text(encoding="utf-8")
    assert "api.siliconflow.cn" not in raw
    cfg = L.load_config()
    assert not (cfg.get("default") or {}).get("url")
    for name, prof in (cfg.get("profiles") or {}).items():
        if name == "debate" or not isinstance(prof, dict):
            continue
        assert not str(prof.get("url") or "").strip(), f"profiles.{name} 不应写死端点"


def test_higher_tiers_never_silently_fall_back_to_cheap():
    """三档的意义是「贵的用在刀刃上」，不是「哪里都省」。深档/裁决档必须仍是付费推理模型。"""
    for name in ("detective_deep", "judge_pro"):
        assert "Flash" in L.profile_config(name)["model"]
        assert L.profile_config(name)["model"] != L.profile_config("detective_fast")["model"]


def test_config_has_no_plaintext_key():
    raw = Path("config/llm.json").read_text(encoding="utf-8")
    assert "sk-" not in raw, "配置文件里不许出现明文 Key"
    assert "${ENV:LLM_TOKEN}" in raw


def test_usage_normalized_across_vendors():
    deepseek = {"usage": {"prompt_tokens": 100, "completion_tokens": 20,
                          "total_tokens": 120, "prompt_cache_hit_tokens": 80,
                          "completion_tokens_details": {"reasoning_tokens": 5}}}
    openai = {"usage": {"prompt_tokens": 100, "completion_tokens": 20,
                        "prompt_tokens_details": {"cached_tokens": 70}}}
    a, b = L._usage_of(deepseek), L._usage_of(openai)
    assert a["cached_tokens"] == 80 and b["cached_tokens"] == 70
    assert a["prompt_tokens"] == 100 and a["completion_tokens"] == 20
    assert L._usage_of({}) == {}


def test_cost_summary_uses_cached_price_and_flags_unpriced():
    calls = [
        {"profile": "detective_deep",
         "usage": {"model": "deepseek-ai/DeepSeek-V4.1-Flash",
                   "prompt_tokens": 1_000_000, "cached_tokens": 500_000,
                   "completion_tokens": 0}},
        {"profile": "detective_fast",
         "usage": {"model": "THUDM/GLM-4-9B-0414", "prompt_tokens": 1000,
                   "cached_tokens": 0, "completion_tokens": 100}},
        {"profile": "chat", "usage": {"model": "unknown-model", "prompt": 10,
                                      "cached": 0, "completion": 10}},
    ]
    out = bond_agent.cost_summary(calls)
    # 50 万非缓存 × 1 元/百万 + 50 万缓存 × 0.02/百万 = 0.5 + 0.01
    assert abs(out["rows"][0]["cost"] - 0.51) < 1e-9
    assert out["rows"][1]["cost"] == 0.0          # 免费档
    assert out["missing"] == ["unknown-model"]    # 未定价要单列，不能默默当 0
    assert abs(out["total"] - 0.51) < 1e-9


def test_cost_summary_empty_when_endpoint_gives_no_usage():
    out = bond_agent.cost_summary([{"profile": "chat", "usage": {}}])
    assert out["rows"] == [] and out["total"] == 0.0


def test_news_file_param_actually_reads_file(tmp_path):
    """`--news-file` 曾经是死参数（只认 NEWS_FEED_FILE），这里把行为钉住。"""
    feed = tmp_path / "news.json"
    feed.write_text(json.dumps([{"title": "国债收益率上行 债市走弱",
                                 "summary": "10年国债收益率上行1bp"}],
                               ensure_ascii=False), encoding="utf-8")
    got = NewsSearcher(limit=5).collect({"keywords": "国债", "file": str(feed)})
    assert got["events"], got
    assert got["source"].startswith("file:")


def test_news_text_param_actually_reads_text():
    got = NewsSearcher(limit=5).collect({"keywords": "国债", "text": "国债收益率上行，债价下跌"})
    assert got["events"], got
    assert got["source"] == "text"


def test_debate_tier_is_separate_from_think():
    """辩论单独一档，而且是第三个模型：辩手用 Pro，经理/分析师用 Flash，不挤在一起。

    辩论档默认走 DeepSeek 官方（模型名 `deepseek-reasoner`，即官方 Pro 档），
    改回硅基时模型名是 `deepseek-ai/DeepSeek-V4-Pro`——两种都算「Pro 档」，所以这里
    按档位语义判，不按某一家起的名字判。
    """
    from examples.detective_panel import project as P

    debate = L.profile_config("debate")
    think = L.profile_config("detective_deep")
    assert ("Pro" in debate["model"]) or ("reasoner" in debate["model"]), debate["model"]
    assert debate["model"] != think["model"]
    assert P.CHALLENGER["profile"] == "debate"
    assert P.MANAGER["profile"] == "detective_deep"          # 经理是思考档
    assert {p["profile"] for p in P.DETECTIVES if p.get("side") in ("BULL", "BEAR")} == {"debate"}
    analysts = [p for p in P.DETECTIVES if p.get("side") == "ANALYST"]
    assert all(a["profile"] == "detective_deep" for a in analysts)


def test_three_tiers_are_three_distinct_models():
    """用户口径：fast / think / debate 是三个模型，不是三档共用两个模型。"""
    models = {name: L.profile_config(name)["model"]
              for name in ("detective_fast", "detective_deep", "debate")}
    assert len(set(models.values())) == 3, models
    assert models["detective_fast"] == "THUDM/GLM-4-9B-0414"


def test_three_named_tiers_map_to_expected_roles():
    """fast=判别（triage）、think=判断（经理/分析师）、debate=辩论（正反方）。"""
    from examples.detective_panel.panel_config import triage_cfg
    assert triage_cfg()["profile"] == "detective_fast"
