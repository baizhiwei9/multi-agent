"""验证官取数脚本：财报日历（美股 / A 股两路，前后各一个月）。

    # 走 DataHub（生产口径，推荐）
    python examples/detective_panel/fetch_earnings.py --today 2026-12-04 \
        --datahub-path /path/to/datahub-multi-tier \
        --market all --back 30 --ahead 30

    # 不接 DataHub 时直连源（调试口径，需装 akshare）
    python examples/detective_panel/fetch_earnings.py --today 2026-12-04 \
        --source akshare --market us --back 30 --ahead 30

stdout 输出：
    {"events": [...], "verifications": [...], "meta": {...}}

`events` 可直接喂给 ``run_topic --calendar``（会与机制日历合并）；
`verifications` 是验证官按财务日历排出的验证点（需要发言里的证伪条件）。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from multi_agent.frameworks.events.earnings import EarningsCalendar  # noqa: E402
from multi_agent.frameworks.verification import Verifier              # noqa: E402

_COLS = ["date", "symbol", "name", "market", "fiscal_period", "session", "eps_forecast", "source"]


def _parse(value: Any) -> date:
    # pandas 的 NaT 是 datetime 的子类：不先拦会把它当日期返回，
    # 后面与 date 比较直接 TypeError（实测巨潮表里大量 NaT）。
    if value is None or str(value) in ("NaT", "nan", "None", ""):
        raise ValueError(f"不是日期：{value!r}")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _akshare_fetch(market: str, start: str, end: str) -> List[Dict[str, Any]]:
    """直连兜底：美股用纳斯达克日历，A 股用巨潮预约披露。只有调试时才用。"""
    import akshare as ak                                    # 可选依赖

    first, last = _parse(start), _parse(end)
    rows: List[Dict[str, Any]] = []
    if market == "us":
        import urllib.request
        ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 Chrome/120 Safari/537.36"}
        day = first
        while day <= last:
            if day.weekday() < 5:
                url = (f"https://api.nasdaq.com/api/calendar/earnings"
                       f"?date={day.isoformat()}")
                try:
                    req = urllib.request.Request(url, headers=ua)
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        data = json.loads(resp.read().decode("utf-8", "replace"))
                    for rec in ((data.get("data") or {}).get("rows") or []):
                        sym = str(rec.get("symbol") or "").strip().upper()
                        if not sym:
                            continue
                        rows.append({"obs_date": day.isoformat(), "symbol": sym,
                                     "name": str(rec.get("name") or ""),
                                     "market": "US",
                                     "fiscal_period": str(rec.get("fiscalQuarterEnding") or ""),
                                     "session": str(rec.get("time") or ""),
                                     "eps_forecast": rec.get("epsForecast"),
                                     "source": "nasdaq"})
                except Exception:                          # noqa: BLE001 — 单日失败继续
                    pass
            day += timedelta(days=1)
        return rows
    # A 股：报告期按窗口枚举
    from multi_agent.frameworks.events.earnings import load_windows
    periods = [f"{y}{s}" for y in (first.year - 1, first.year, last.year)
               for s in ("年报", "三季", "半年", "一季")]
    for period in dict.fromkeys(periods):
        try:
            df = ak.stock_report_disclosure(market="沪深京", period=period)
        except Exception:                              # noqa: BLE001
            continue
        if df is None or len(df) == 0:
            continue
        for rec in df.to_dict("records"):
            for key in ("初次变更", "二次变更", "三次变更", "首次预约", "实际披露"):
                raw = rec.get(key)
                if raw in (None, ""):
                    continue
                try:
                    day = _parse(raw)
                except (ValueError, TypeError):
                    continue
                if first <= day <= last:
                    rows.append({"obs_date": day.isoformat(),
                                 "symbol": str(rec.get("股票代码") or ""),
                                 "name": str(rec.get("股票简称") or ""),
                                 "market": "CN", "fiscal_period": period,
                                 "session": "", "eps_forecast": None,
                                 "source": "cninfo"})
                    break
    return rows


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="验证官：财报日历（美股/A股，前后一个月）")
    ap.add_argument("--today", default=None, help="基准日 YYYY-MM-DD，默认今天")
    ap.add_argument("--back", type=int, default=30, help="往前看几天，默认 30")
    ap.add_argument("--ahead", type=int, default=30, help="往后看几天，默认 30")
    ap.add_argument("--market", default="all", choices=["all", "us", "cn"])
    ap.add_argument("--source", default="auto", choices=["auto", "datahub", "akshare"],
                    help="auto：有 --datahub-path 走 DataHub，否则 akshare")
    ap.add_argument("--datahub-path", default=None,
                    help="datahub-multi-tier 仓库路径（用其中 api.py query）")
    ap.add_argument("--claim-file", default=None,
                    help="可选：发言/裁决 JSON，用来排验证点")
    ap.add_argument("--out", default=None, help="结果写入文件；默认 stdout")
    args = ap.parse_args(argv)

    today = _parse(args.today or date.today().isoformat())
    markets = ["us", "cn"] if args.market == "all" else [args.market]
    hub_cmd = None
    if args.source in ("auto", "datahub") and args.datahub_path:
        api = Path(args.datahub_path).resolve() / "api.py"
        hub_cmd = (f'{sys.executable} "{api}" query {{dataset}} '
                   f'--start {{start}} --end {{end}}')
    fetch = _akshare_fetch if (args.source == "akshare" or
                               (args.source == "auto" and not hub_cmd)) else None

    cal = EarningsCalendar(today=today, fetch=fetch, hub_cmd=hub_cmd,
                           back=args.back, ahead=args.ahead, markets=markets)
    scan = cal.scan()
    verifier = Verifier(today=today, events=scan["events"])
    claims: List[Dict[str, Any]] = []
    if args.claim_file:
        try:
            with open(args.claim_file, encoding="utf-8") as fh:
                data = json.load(fh)
            claims = data if isinstance(data, list) else data.get("transcript") or []
        except (OSError, ValueError):
            claims = []
    verified = verifier.run(claims)

    out = {"events": scan["events"],
           "verifications": verified["verifications"],
           "unverified": verified["unverified"],
           "meta": {**scan["meta"], "verifier": verified["meta"]}}
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"写入 {args.out}（{len(scan['events'])} 条日历 / "
              f"{len(verified['verifications'])} 条验证点）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())