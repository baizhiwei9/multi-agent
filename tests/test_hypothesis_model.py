"""假设对象：实验绑定和多路证据字段必须原样保留，不能在构造时丢掉。"""
from multi_agent.frameworks.hypothesis import make


def test_make_preserves_evidence_links():
    h = make("因子 A 能提高收益", "按同口径跑 2021-2026 回测",
             "全区间收益不高于基线", experiment_id="cfg_a",
             routes=[{"route": "s1", "verdict": "supported"}],
             meta={"round": 1})
    assert h["experiment_id"] == "cfg_a"
    assert h["routes"] == [{"route": "s1", "verdict": "supported"}]
    assert h["meta"] == {"round": 1}


def test_make_defaults_are_empty():
    h = make("因子 A 能提高收益", "按同口径跑 2021-2026 回测",
             "全区间收益不高于基线")
    assert h["experiment_id"] == ""
    assert h["routes"] == []
    assert h["meta"] == {}


def test_english_action_words_and_case_insensitive_validation():
    h = make(
        "A regime-aware mixture should reduce drawdown",
        "Run shadow version; implement dynamic volatility thresholds and measure MDD",
        "Full return <= 10 or MDD >= 20",
    )
    assert h["claim"] and h["test"]


def test_chinese_action_words_apply_compare_integrate():
    h = make("状态集群能被流形几何刻画", "应用层次聚类，比较 full 与 MDD，在 2021-2026 回测",
             "full 收益不高于 baseline")
    assert h["test"] and h["claim"]
