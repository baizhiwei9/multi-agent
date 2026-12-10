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


def fund_direction(window: int = 5) -> dict:
    """资金方向：DR007 的 5 日变动 + 20 日均值。取不到就抛，让上层写「未接入」。"""
    from data_hub.core.private_edb import get_series

    df = get_series("LIQ.CN.DR007")
    df = df.dropna().sort_values("date")
    if len(df) < 2:
        raise ValueError("LIQ.CN.DR007 数据不足")
    cur = float(df.iloc[-1]["value"])
    back = float(df.iloc[-1 - min(window, len(df) - 1)]["value"])
    chg_bp = (cur - back) * 100
    ma20 = float(df.tail(20)["value"].mean())
    if chg_bp <= -3:
        direction = "转松"
    elif chg_bp >= 3:
        direction = "收紧"
    else:
        direction = "平稳"
    return {"date": str(df.iloc[-1]["date"])[:10], "dr007": round(cur, 4),
            "chg_5d_bp": round(chg_bp, 1), "ma20": round(ma20, 4),
            "dir": direction, "window": int(min(window, len(df) - 1))}


def decide(pct: float, fund_dir: str) -> tuple:
    """分位 × 资金方向 → 给结论；极值但方向不符时只说“缺催化”，不硬给方向。"""
    if pct <= 0.08:
        if fund_dir == "转松":
            return "做陡（利差偏窄 + 资金转松）", "做陡"
        return "偏窄，但缺催化（资金未转松）", "观察"
    if pct >= 0.92:
        if fund_dir == "收紧":
            return "做平（利差偏阔 + 资金收紧）", "做平"
        return "偏阔，但缺催化（资金未收紧）", "观察"
    return "无信号（利差中位）", "无信号"


def probe(window: int = 250) -> dict:
    root = _datahub_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from data_hub.core.private_edb import get_series  # 延迟导入：探针失败不该拖垮整局

    df = get_series("RATE.SPREAD.CN.10Y2Y")
    df = df.dropna().sort_values("date").tail(window)
    if df.empty:
        raise ValueError("RATE.SPREAD.CN.10Y2Y 无数据")
    last = df.iloc[-1]
    value = float(last["value"])
    pct = float((df["value"] <= value).mean())

    fund, fund_note = {}, ""
    try:
        fund = fund_direction()
    except Exception as exc:  # noqa: BLE001 - 资金面拿不到就明说，不猜方向
        fund_note = f"DR007 未取到（{type(exc).__name__}: {exc}），资金方向未知"
    state, decision = decide(pct, fund.get("dir") or "") if fund else (
        ("低位（利差偏窄）" if pct <= 0.08 else
         "高位（利差偏阔）" if pct >= 0.92 else "中位"), "缺资金方向，无法判定")
    # 自证用：真正读的是哪个库（隔离 HOME 后最容易在这里悄悄换源）
    try:
        from data_hub.core.dbpath import resolve_db_path
        data_home = str(resolve_db_path())
    except Exception:  # noqa: BLE001 - 取不到就退回目录，不编路径
        data_home = os.environ.get("DATAHUB_HOME") or str(root)
    sample = int(len(df))
    out = {"date": str(last["date"])[:10], "spread_bp": round(value, 2),
           "pct_250d": round(pct, 3), "window": sample,
           "window_requested": int(window),
           "sufficient": sample >= int(window),   # 样本不够就别把 N 日分位冒充 250 日
           "data_home": data_home,          # 自证：换数据源时这里会变，别装看不见
           "state": state, "decision": decision}
    short = "" if sample >= int(window) else (
        f"样本不足：库内只有 {sample} 个交易日（不足 {int(window)} 日），"
        f"pct_250d 实为 {sample} 日分位，口径不等同 250 日")
    if fund:
        out.update({"dr007": fund["dr007"], "dr007_date": fund["date"],
                    "dr007_chg_5d_bp": fund["chg_5d_bp"], "dr007_ma20": fund["ma20"],
                    "fund_dir": fund["dir"]})
    notes = [x for x in (short, fund_note) if x]
    if notes:
        out["note"] = "；".join(notes)
    return out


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
