"""利差探针：给风控席一个可核对的事实，而不是让它自己算分位。

输出（stdout JSON）：

    {"date": "2026-11-26", "spread_bp": 38.78, "pct_250d": 0.46,
     "state": "中位", "slope_hint": "无信号", "note": "..."}

口径：10Y−2Y（`RATE.SPREAD.CN.10Y2Y`，单位 bp）；分位取最近 250 个交易日；
判定阈值照「债券分析」技能：<0.08 谈做陡、>0.92 谈做平，且**必须叠加资金方向**——
资金方向（DR007）本探针没接，所以极端分位也只给「缺催化」，不给方向。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _datahub_root() -> Path:
    env = os.environ.get("DATAHUB_ROOT") or ""
    if env:
        return Path(env).expanduser().resolve()
    return (REPO_ROOT.parent.parent / "projects" / "AnchorStructor" / "datahub-multi-tier").resolve()


def probe(window: int = 250) -> dict:
    root = _datahub_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from data_hub import edb            # 延迟导入：探针失败不该拖垮整局

    df = edb.get_series("RATE.SPREAD.CN.10Y2Y")
    df = df.dropna().sort_values("date").tail(window)
    if df.empty:
        raise ValueError("RATE.SPREAD.CN.10Y2Y 无数据")
    last = df.iloc[-1]
    value = float(last["value"])
    pct = float((df["value"] <= value).mean())
    if pct <= 0.08:
        state, hint = "低位（利差偏窄）", "可谈做陡，但需资金转松确认"
    elif pct >= 0.92:
        state, hint = "高位（利差偏阔）", "可谈做平，但需资金收紧确认"
    else:
        state, hint = "中位", "无信号"
    data_home = os.environ.get("DATAHUB_HOME") or str(root)
    return {"date": str(last["date"])[:10], "spread_bp": round(value, 2),
            "pct_250d": round(pct, 3), "window": int(len(df)),
            "data_home": data_home,          # 自证：换数据源时这里会变，别装看不见
            "state": state, "slope_hint": hint,
            "note": "DR007 方向未接入；极端分位也只说缺催化，不给方向"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--window", type=int, default=250)
    args = ap.parse_args()
    try:
        data = probe(args.window)
    except Exception as exc:  # noqa: BLE001 - 取不到就把原因写进 stdout，让上层看见
        print(json.dumps({"ok": False, "reason": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **data}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
