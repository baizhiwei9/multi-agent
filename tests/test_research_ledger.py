from multi_agent.frameworks.research.ledger import CompletionLedger, StepSpec


def spec(i="a", deps=None, debate=True):
    return StepSpec(id=i, question="2025 收益能否超过 10%",
                    acceptance={"key": "ret2025", "op": "gte", "value": 0.1},
                    refute=[{"key": "ret2025", "op": "lt", "value": 0}],
                    reproducibility={"source": "akdata", "window": "2025"},
                    depends_on=deps or [], debate_required=debate)


def test_cannot_pass_without_evidence_or_debate():
    led = CompletionLedger([spec()])
    led.start("a")
    out = led.complete("a")
    assert out["state"] == "needs_evidence"
    led.add_evidence("a", "reports/run.json")
    led.debate("a", "pro", "收益提升", "reports/pro.json")
    led.debate("a", "con", "回撤扩大", "reports/con.json")
    out = led.complete("a")
    assert out["state"] == "needs_judge"
    led.judge("a", "pass", "证据足够")
    out = led.complete("a")
    assert out["state"] == "passed"
    assert led.summary()["ready"] is True


def test_dependency_blocks_and_refute_fails():
    led = CompletionLedger([spec("a"), spec("b", deps=["a"])])
    led.start("b")
    assert led.records["b"].state == "blocked"
    led.add_evidence("a", "x")
    led.debate("a", "pro", "可复现", "pro.json")
    led.debate("a", "con", "样本外不足", "con.json")
    led.judge("a", "pass")
    led.complete("a")
    assert led.records["a"].state == "passed"
    led.start("b")
    led.add_evidence("b", "y")
    led.judge("b", "pass")
    out = led.complete("b", refute_hit=True)
    assert out["state"] == "failed"


def test_no_debate_required_option():
    led = CompletionLedger([spec(debate=False)], require_debate=False)
    led.add_evidence("a", "x")
    assert led.complete("a")["state"] == "passed"
