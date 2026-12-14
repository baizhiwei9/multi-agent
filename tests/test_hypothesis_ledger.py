"""假设级台账：记假设→检验→结论→原因，可查重。"""
from __future__ import annotations

import json

from multi_agent.frameworks.research.hypothesis_ledger import HypothesisLedger


def _h(claim="动量在 2025 有效", test="跑 Top5 月度回测", falsify="收益不高于等权"):
    return {"claim": claim, "test": test, "falsify_if": falsify}


def test_record_and_read(tmp_path):
    led = HypothesisLedger(tmp_path / "h.jsonl")
    row = led.record(_h(), "supported", reason="两路同向", scope="2025-2026")
    assert row["claim"] == "动量在 2025 有效"
    rows = led.rows()
    assert len(rows) == 1
    assert rows[0]["verdict"] == "supported"
    assert rows[0]["scope"] == "2025-2026"


def test_refuted_also_recorded(tmp_path):
    led = HypothesisLedger(tmp_path / "h.jsonl")
    led.record(_h(), "refuted", reason="弱市跑输", scope="2021-2022")
    assert led.summary() == {"refuted": 1}


def test_lookup_by_claim_and_scope(tmp_path):
    led = HypothesisLedger(tmp_path / "h.jsonl")
    led.record(_h("动量有效"), "supported", scope="2025")
    led.record(_h("动量有效"), "refuted", scope="2021")
    led.record(_h("低波有效"), "inconclusive", scope="2025")

    assert len(led.lookup("动量")) == 2
    assert len(led.lookup("动量", scope="2025")) == 1
    assert led.lookup("动量", scope="2025")[0]["verdict"] == "supported"


def test_seen_dedup(tmp_path):
    led = HypothesisLedger(tmp_path / "h.jsonl")
    led.record(_h("动量有效"), "refuted", scope="2021")
    assert led.seen("动量有效", scope="2021") is True
    assert led.seen("动量有效", scope="2025") is False
    assert led.seen("别的假设", scope="2021") is False


def test_bad_json_line_skipped(tmp_path):
    p = tmp_path / "h.jsonl"
    p.write_text('{"claim":"ok","verdict":"supported"}\n{not json}\n', encoding="utf-8")
    led = HypothesisLedger(p)
    rows = led.rows()
    assert len(rows) == 1
    assert rows[0]["claim"] == "ok"


def test_summary_counts(tmp_path):
    led = HypothesisLedger(tmp_path / "h.jsonl")
    led.record(_h("a"), "supported")
    led.record(_h("b"), "supported")
    led.record(_h("c"), "inconclusive")
    assert led.summary() == {"supported": 2, "inconclusive": 1}

def test_evidence_link_fields_and_feedback(tmp_path):
    led = HypothesisLedger(tmp_path / "h.jsonl")
    h = {**_h("因子 A 有效"), "experiment_id": "cfg_a",
         "routes": [{"route": "s1", "verdict": "supported"}]}
    row = led.record(h, "inconclusive", scope="s", reason="待验",
                     experiment_id="cfg_a", round_no=2,
                     meta={"model": "deepseek-r1"})
    assert row["experiment_id"] == "cfg_a"
    assert row["round"] == 2
    assert row["meta"] == {"model": "deepseek-r1"}
    led.record(h, "supported", scope="s", reason="两段都改善",
               experiment_id="cfg_a", round_no=2)
    fb = led.feedback(scope="s", limit=10)
    assert len(fb) == 1
    assert fb[0]["verdict"] == "supported"
    assert fb[0]["experiment_id"] == "cfg_a"
