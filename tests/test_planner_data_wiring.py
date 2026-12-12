"""票据 → 原因 → 取数 → 裁决 这条链路的离线测试。

三件事分开测，互不背锅：
1. **票据 → 原因**：字段映射（expect/refute/reproducibility）是否忠实，缺 refute 的票
   是否被拒；
2. **取数**：缺数只进 missing，不补 0；9 个动作是否都挂到了 capability 上；
3. **裁决**：missing → UNJUDGEABLE、命中 expect → SUPPORTED、命中 refute → REFUTED；
4. **端到端**：`examples/industry_verdict/run.py --fixture` 能跑出四值之一 + 带残差的报告。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from multi_agent.integrations import adjudicate as adj
from multi_agent.integrations import market_data as md
from multi_agent.integrations import planner as P

ROOT = Path(__file__).resolve().parents[1]
GOAL = "判断半导体行业未来一个季度的相对强弱与驱动"
FOUR = ("SUPPORTED", "REFUTED", "UNDETERMINED", "UNJUDGEABLE")


@pytest.fixture(scope="module")
def industry_built():
    out = P.build("industry", GOAL, industry="半导体")
    assert out["ok"], out
    return out


@pytest.fixture(scope="module")
def industry_causes(industry_built):
    doc = P.causes(industry_built, asof="2026-12-11")
    assert doc["ok"], doc
    return doc


# ---------------------------------------------------------------- 1. 票据 → 原因
def test_causes_maps_expect_refute_and_reproducibility(industry_causes):
    causes = {c["id"]: c for c in industry_causes["causes"]}
    assert sorted(causes) == ["flow", "momentum", "policy", "prosperity",
                              "ranking", "valuation"]
    c = causes["ranking"]
    # expect 来自 accept（key 型直传），refute 来自票据，不做任何"聪明"转换
    assert c["expect"] == [{"key": "excess_return", "op": "gt", "value": 0}]
    assert c["refute"] == [{"key": "excess_return", "op": "lt", "value": 0}]
    rep = c["reproducibility"]
    assert rep["source"] and rep["window"] and rep["entry"]
    assert rep["entry"] == "market_data.ranking"          # entry_prefix + action
    assert rep["asof"] == "2026-12-11"
    assert c["check"]["capability"] == "industry"
    assert c["statement"] == "判断半导体行业未来一个季度的相对强弱与驱动：相对基准的强弱排序与超额是多少"


def test_causes_are_accepted_by_adjudicate_plan(industry_causes):
    """causes() 的产物必须直接能进裁决：plan() 的不可证伪/不可复现检查全过。"""
    out = adj.plan(industry_causes["claim"], industry_causes["causes"], asof="2026-12-11")
    assert out["ok"], out
    assert len(out["causes"]) == 6          # 五票 + momentum 动量票


def test_industry_ticket_without_refute_is_rejected(industry_built):
    items = [dict(t) for t in industry_built["tickets"]]
    items[0].pop("refute")
    bad = P.tickets(industry_built["spec"], items, require_refute=True)
    assert bad["ok"] is False
    assert any("refute" in e and items[0]["id"] in e for e in bad["errors"]), bad

    # generic 模板不要求 refute：老用法不受影响
    spec = {"goal": "把事做完", "acceptance": [{"statement": "给出结论", "judge": "rule"}]}
    ticket = {"id": "t1", "question": "一件事", "produces": "v",
              "accept": {"key": "x", "op": "gt", "value": 0},
              "check": {"capability": "c", "action": "a"}}
    assert P.tickets(spec, [ticket])["ok"]
    assert P.tickets(spec, [ticket], require_refute=True)["ok"] is False


def test_stock_template_tickets_all_have_refute():
    out = P.build("stock", "判断 600519 未来一个月方向", code="600519.SH")
    assert out["ok"], out
    for t in out["tickets"]:
        assert t["refute"], t
        assert all(x.get("key") and x.get("op") for x in t["refute"])


def test_rule_type_accept_cannot_become_expect():
    """rule 型 accept 不猜：宁可拒，也不编一个 metrics 键。"""
    spec = {"goal": "判某行业强弱", "acceptance": [{"statement": "给出超额", "judge": "data"}]}
    items = [{"id": "t1", "question": "一件事", "produces": "v",
              "accept": {"rule": "trend_vote in (up, down)"},
              "refute": [{"key": "x", "op": "lt", "value": 0}],
              "check": {"capability": "c", "action": "a"}}]
    tk = P.tickets(spec, items)
    assert tk["ok"]
    bad = P.causes(tk, asof="2026-12-11")
    assert bad["ok"] is False
    assert any("rule" in e and "t1" in e for e in bad["errors"]), bad


def test_causes_flags_ticket_without_action():
    tk = {"spec": {"goal": "判某行业强弱"}, "tickets": [
        {"id": "t1", "question": "一件事", "accept": {"key": "x", "op": "gt", "value": 0},
         "refute": [{"key": "x", "op": "lt", "value": 0}], "check": {"capability": "c"}}]}
    bad = P.causes(tk)
    assert bad["ok"] is False
    assert any("t1" in e and "reproducibility" in e for e in bad["errors"]), bad


# ---------------------------------------------------------------- 2. 缺数 → UNJUDGEABLE
def test_missing_data_yields_unjudgeable(industry_causes, monkeypatch):
    """取数层返回的 missing 只进 missing：judge 判 UNJUDGEABLE，不抛异常、不补值。"""
    # 显式模拟「库内无 policy 表」：不依赖真实库状态（表可能已被 collector 落库）
    monkeypatch.setattr(md, "_policy_rows_since", lambda start: ([], False))
    monkeypatch.setattr(md, "_hub_rows", lambda *a, **k: [])
    fetched = md.industry_policy("半导体", since="20260601")
    assert fetched["metrics"] == {}
    assert set(fetched["missing"]) == {"policy_hits", "policy_recent"}
    assert fetched["source"] and fetched["window"]

    cause = next(c for c in industry_causes["causes"] if c["id"] == "policy")
    ev = md.evidence(cause, fetched)
    out = adj.judge(cause, ev)
    assert out["verdict"] == "UNJUDGEABLE"
    assert "policy_hits" in out["reason"]


def test_handler_never_fills_zero(monkeypatch):
    """表/标的缺失时不许"补 0 当真值"：risk_high 必须是缺，不是 0。"""
    monkeypatch.setattr(md, "_hub_rows", lambda dt, key: [])
    monkeypatch.setattr(md, "_table_exists", lambda name: False)   # 显式模拟「表不存在」
    ev = md.equity_risk("600519.SH")
    assert ev["metrics"] == {} and set(ev["missing"]) == {"risk_high", "risk_mid"}
    out = adj.judge({"id": "risk", "expect": [{"key": "risk_high", "op": "eq", "value": 0}],
                     "refute": [{"key": "risk_high", "op": "gte", "value": 1}]}, ev)
    assert out["verdict"] == "UNJUDGEABLE"               # 不是 SUPPORTED


def test_risk_zero_events_is_judgeable(monkeypatch):
    """表在、该股窗口内零条 → risk_high=0，可判（是「没事件」，不是「没数据」）。"""
    import sqlite3

    con = sqlite3.connect(":memory:")
    con.execute("create table announcement_risk(trade_date, ts_code, risk_level)")
    monkeypatch.setattr(md, "_table_exists", lambda name: True)
    monkeypatch.setattr(md, "_market_db", lambda: con)
    monkeypatch.setattr(md, "_hub_rows", lambda *a, **k: [])
    ev = md.equity_risk("600519.SH", since="20260601")
    assert ev["metrics"] == {"risk_high": 0, "risk_mid": 0}
    assert ev["missing"] == []


def test_technical_reports_missing_when_bars_too_short(monkeypatch):
    """bar 数不够就算不出均线关系：缺那个指标，不外推、不补 False。"""
    bars = [(f"600519.SH", f"2026120{i % 9 + 1}", {"close": 100 + i, "vol": 1000 + i})
            for i in range(30)]
    monkeypatch.setattr(md, "_hub_rows", lambda dt, key: bars)
    ev = md.equity_technical("600519.SH")
    assert "ma40_above_ma160" in ev["missing"]
    assert "ret20" in ev["metrics"] and ev["metrics"]["ret20"] > 0


# ---------------------------------------------------------------- 3. 有数 → SUPPORTED / REFUTED
def test_mocked_metrics_support_or_refute(industry_causes):
    causes = {c["id"]: c for c in industry_causes["causes"]}
    sup = adj.judge(causes["ranking"], {"metrics": {"excess_return": 1.9}})
    assert sup["verdict"] == "SUPPORTED"
    ref = adj.judge(causes["ranking"], {"metrics": {"excess_return": -1.2}})
    assert ref["verdict"] == "REFUTED"
    # 有值但不支持也不反证 → 未定（不给"看起来还行"这种判法）
    assert adj.judge(causes["valuation"], {"metrics": {"pe_pct": 50}})["verdict"] == "UNDETERMINED"


# ---------------------------------------------------------------- 4. 动作注册齐全
def test_register_covers_nine_actions():
    from multi_agent.client import AgentRuntime
    roles = [{"name": "equity", "actions": ["fundamental", "technical", "flow", "risk"]},
             {"name": "industry", "actions": ["prosperity", "flow", "valuation",
                                             "policy", "ranking"]}]
    rt = AgentRuntime("http://127.0.0.1:9", "market-data-test", roles)
    md.register(rt)
    want = {("equity", "fundamental"), ("equity", "technical"), ("equity", "flow"),
            ("equity", "risk"), ("industry", "prosperity"), ("industry", "flow"),
            ("industry", "valuation"), ("industry", "policy"), ("industry", "ranking")}
    assert want <= set(rt.handlers())
    # handler 签名 (p, c) 且能把 params 里的 industry 传下去；缺库时也回统一信封
    fn = rt.handlers()[("industry", "valuation")]
    out = fn({"industry": "半导体", "goal": "忽略叙述"}, {})
    assert {"metrics", "missing", "source", "window"} <= set(out)
    assert isinstance(out["metrics"], dict) and isinstance(out["missing"], list)


def test_planner_register_exposes_causes(industry_built):
    from multi_agent.client import AgentRuntime
    rt = AgentRuntime("http://127.0.0.1:9", "planner-test",
                      [{"name": "planner", "actions": list(P.ACTIONS)}])
    P.register(rt)
    assert ("planner", "causes") in rt.handlers()
    out = rt.handlers()[("planner", "causes")]({"tickets": industry_built}, {})
    assert out["ok"] and out["claim"]["statement"] == GOAL


# ---------------------------------------------------------------- 5. 端到端（fixture）
def test_end_to_end_fixture():
    out_dir = ROOT / "examples" / "industry_verdict" / "out"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "industry_verdict" / "run.py"),
         "--industry", "半导体", "--asof", "2026-12-11", "--fixture"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    verdict = json.loads((out_dir / "verdict.json").read_text(encoding="utf-8"))["verdict"]
    assert verdict["claim_state"] in FOUR
    assert verdict["data_mode"] == "fixture"
    assert verdict["residuals"]                          # fixture 里 policy 故意缺数
    report = (out_dir / "report.md").read_text(encoding="utf-8")
    for needle in ("残差", "结论边界", verdict["claim_state"]):
        assert needle in report
    assert str(out_dir / "report.md") in proc.stdout     # 打印报告路径


# ---------------------------------------------------------------- 6. 政策票的行业别名口径
def test_policy_parent_industry_alias_matches(monkeypatch):
    """表里打的是申万一级「电子」，票据问「半导体」——按别名命中，不能误判缺数。"""
    from multi_agent.integrations import market_data as md

    monkeypatch.setattr(md, "_hub_rows", lambda *a, **k: [])
    monkeypatch.setattr(md, "_policy_rows_since", lambda start: (
        [("电子", "20260803", {"industries": ["电子"],
                               "title": "集成电路布图设计保护条例"})], True))
    got = md.industry_policy("半导体", since="20260601")
    assert got["metrics"]["policy_hits"] == 1
    assert got["missing"] == []
    assert got["asof"] == "20260803"


def test_policy_zero_hits_is_judgeable(monkeypatch):
    """表在、窗口内零条 → policy_hits=0，可判（是「没政策」，不是「没数据」）。"""
    from multi_agent.integrations import market_data as md

    monkeypatch.setattr(md, "_hub_rows", lambda *a, **k: [])
    monkeypatch.setattr(md, "_policy_rows_since", lambda start: ([], True))
    got = md.industry_policy("半导体", since="20260601")
    assert got["metrics"] == {"policy_hits": 0}
    assert got["missing"] == []


def test_policy_missing_table_is_unjudgeable(monkeypatch):
    from multi_agent.integrations import market_data as md

    monkeypatch.setattr(md, "_hub_rows", lambda *a, **k: [])
    monkeypatch.setattr(md, "_policy_rows_since", lambda start: ([], False))
    got = md.industry_policy("半导体", since="20260601")
    assert "policy_hits" in got["missing"]


# ---------------------------------------------------------------- 7. 股票端到端（fixture）
def test_end_to_end_stock_fixture():
    """股票模板四票：fixture 下全判、报告落盘、退出码 0。"""
    out_dir = ROOT / "examples" / "stock_verdict" / "out"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "stock_verdict" / "run.py"),
         "--code", "600519.SH", "--asof", "2026-12-11", "--fixture"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    verdict = json.loads((out_dir / "stock_verdict.json").read_text(encoding="utf-8"))["verdict"]
    assert verdict["claim_state"] in FOUR
    assert verdict["code"] == "600519.SH"
    assert verdict["data_mode"] == "fixture"
    report = (out_dir / "stock_report.md").read_text(encoding="utf-8")
    for needle in ("残差", "结论边界", verdict["claim_state"]):
        assert needle in report