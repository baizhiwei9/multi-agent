import pytest

from multi_agent.integrations import planner as P


def _spec():
    return {"goal": "判断 2026Q1 某行业相对沪深300的强弱", "acceptance": [{"statement": "给出超额收益", "judge": "data"}]}


def _ticket(tid="t1", **over):
    t = {"id": tid, "question": "这张票回答一件事", "produces": "view",
         "accept": {"key": "x", "op": "ne"},
         "check": {"capability": "c", "action": "a"}}
    t.update(over)
    return t


def test_spec_rejects_vague_and_unjudgeable():
    ok = P.spec("把事做完", [{"statement": "给出方向与置信度", "judge": "rule"}])
    assert ok["ok"]

    bad = P.spec("把事做完", [{"statement": "结果合理充分", "judge": "rule"}])
    assert bad["ok"] is False and any("模糊词" in e for e in bad["errors"])

    no_judge = P.spec("把事做完", [{"statement": "给出方向", "judge": "感觉"}])
    assert no_judge["ok"] is False and any("judge" in e for e in no_judge["errors"])

    assert P.spec("", None)["ok"] is False


def test_tickets_rejections():
    sp = _spec()
    assert P.tickets(sp, [_ticket()])["ok"]

    cases = [
        (_ticket(accept=None), "accept"),
        (_ticket(produces=None), "produces"),
        (_ticket(question="先算估值，并且再算动量"), "一个问题"),
        (_ticket(blocked_by=["ghost"]), "不存在"),
        (_ticket(inputs=["nobody"]), "没有票负责产出"),
    ]
    for items, needle in cases:
        out = P.tickets(sp, [items])
        assert out["ok"] is False and any(needle in e for e in out["errors"]), out

    cyc = [_ticket("a", blocked_by=["b"]), _ticket("b", blocked_by=["a"])]
    assert any("循环依赖" in e for e in P.tickets(sp, cyc)["errors"])


def test_pipeline_shape_from_tickets():
    sp = _spec()
    tk = P.tickets(sp, [
        _ticket("a"), _ticket("b"),
        _ticket("c", blocked_by=["a", "b"], inputs=["view", "view"]),
    ])
    assert tk["ok"]
    spec_pipe = P.pipeline(sp, tk, name="x")
    names = [s["name"] for s in spec_pipe["steps"]]
    assert names == ["a", "b", "c", "verdict", "audit"]
    assert spec_pipe["concurrency"] == 2                    # 只有 a/b 无阻塞
    verdict = next(s for s in spec_pipe["steps"] if s["name"] == "verdict")
    assert verdict["depends_on"] == ["c"]                   # 叶子票
    assert spec_pipe["steps"][-1]["reflow"]["to"] == "verdict"


def test_stock_template_inherits_discipline():
    out = P.build("stock", "判断 510300 未来一个月方向")
    assert out["ok"], out
    assert out["template"] == "stock"
    assert [t["id"] for t in out["tickets"]] == ["fundamental", "technical", "flow",
                                                 "risk", "momentum"]
    assert out["pipeline"]["concurrency"] == 5              # 五条无阻塞的票同波（含动量票）
    # 验收标准由基类校验，子类不能绕过：全部带 judge
    assert all(a["judge"] in ("rule", "data") for a in out["spec"]["acceptance"])


def test_industry_template_has_dependency_and_width():
    out = P.build("industry", "判断半导体行业未来一个季度的强弱")
    assert out["ok"], out
    ids = [t["id"] for t in out["tickets"]]
    assert ids == ["prosperity", "flow", "valuation", "policy", "momentum", "ranking"]
    ranking = next(t for t in out["tickets"] if t["id"] == "ranking")
    assert ranking["blocked_by"] == ["prosperity", "flow", "valuation", "policy"]
    assert sorted(out["leaves"]) == ["momentum", "ranking"]   # 动量票独立成叶子
    assert out["pipeline"]["concurrency"] == 5              # 五条无阻塞的票同波


def test_unknown_template_lists_available():
    out = P.build("no-such", "x")
    assert out["ok"] is False and "stock" in out["available"]