"""决策记忆接线测试：只记「可买」、缺价不结算、同日幂等（全部离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

sys.path.insert(0, str(ROOT / "examples" / "pick_panel"))

import memory_hook  # noqa: E402


def _pool():
    return [
        {"code": "600000.SH", "name": "浦发银行", "seats_n": 2, "as_of": "2026-12-01",
         "reasons": ["席位A：结构确认", "席位B：量能配合"],
         "evidence": [{"as_of": "2026-12-01", "close": 10.0}]},
        {"code": "000001.SZ", "name": "平安银行", "seats_n": 1, "as_of": "2026-12-01",
         "reasons": ["席位A：单席命中"],
         "evidence": [{"as_of": "2026-11-28", "close": 11.0}]},   # 价格不是决策日 → 不许用
    ]


def _verdicts():
    return [{"code": "600000.SH", "verdict": "可买"},
            {"code": "000001.SZ", "verdict": "等确认"}]


def test_price_of_rejects_mismatched_as_of():
    pool = _pool()
    assert memory_hook.price_of(pool[0]) == 10.0
    assert memory_hook.price_of(pool[1]) is None


def test_record_only_buy_and_settle_pending(tmp_path):
    db = str(tmp_path / "mem.db")
    out = memory_hook.record_pool(_pool(), _verdicts(), db_path=db, run_id="pick-2026-12-01",
                                  horizon_days=5, as_of="2026-12-01")
    assert out["recorded_count"] == 1
    assert out["skipped_count"] == 1
    assert out["skipped"][0]["code"] == "000001.SZ"

    # 同日重跑：幂等，不新增
    again = memory_hook.record_pool(_pool(), _verdicts(), db_path=db, run_id="pick-2026-12-01",
                                    horizon_days=5, as_of="2026-12-01")
    assert again["recorded"][0]["created"] is False

    recall = memory_hook.recall_pool(_pool(), db, 3)
    assert recall["count"] == 1 and recall["items"][0]["status"] == "open"

    # 只有决策日及更早的价 → pending（拿它当到期价就是前视/回填）
    settled = memory_hook.settle_from_file(
        db, str(_write(tmp_path / "p1.json",
                       {"prices": {"600000.SH": {"2026-12-01": 10.0}}})), "2026-12-08")
    assert settled["settled_count"] == 0
    assert any(s["reason"] == "missing_price" for s in settled["skipped"])
    recall = memory_hook.recall_pool(_pool(), db, 3)
    assert recall["items"][0]["status"] == "open"

    # 到期价齐 → 结算出收益
    settled = memory_hook.settle_from_file(
        db, str(_write(tmp_path / "p2.json",
                       {"prices": {"600000.SH": {"2026-12-04": 11.0}}})), "2026-12-08")
    assert settled["settled_count"] == 1
    assert settled["settled"][0]["realized_return"] == 0.1
    recall = memory_hook.recall_pool(_pool(), db, 3)
    assert recall["items"][0]["status"] == "settled"
    assert "判断成立" in (recall["items"][0]["reflection"] or "")


def _write(path: Path, payload: dict) -> Path:
    import json
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path