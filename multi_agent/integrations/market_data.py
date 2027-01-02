"""取数层：把票据声明的 `capability/action` 接到真实数据源。

为什么单独一层
--------------
planner 只声明"这张票要回答什么、谁来干"（`check.capability/action`），
adjudicate 只认 `{"metrics": {...}, "missing": [...]}`。中间这一层负责把
"谁来干"变成"拿到哪几个数"，并且**只做取数，不做判断、不做叙事**。

三条硬口径
----------
1. **取不到就进 `missing`**：不补 0、不补默认值、不拿上一期冒充本期。
   缺失是信息（→ UNJUDGEABLE），填一个数才是错误。
2. **外部依赖惰性 import**：`data_hub` / `ak_data` 没装或不在 `sys.path` 时，
   只把该票需要的 key 全丢进 `missing`，不抛异常打断编排。
3. **每个返回都写清 `source` / `asof` / `window`**：报告要能回溯到接口与窗口；
   日期一律 `YYYYMMDD`。

动作与数据源（与 `planner` 票据一一对应）
----------------------------------------
| capability.action | 数据源 | 指标 |
| --- | --- | --- |
| `equity.fundamental` | `ak_data.factors.fundamental.build_fundamental_panel`（PIT 日频） | revenue_growth / roe / gross_profitability |
| `equity.technical` | `data_hub` 日线 `stock_daily`（`api.query("micro.stock")` 同源） | ma40_above_ma160 / ret20 / vol_ratio |
| `equity.flow` | `data_hub` `micro.moneyflow`（新表） | main_net / main_net_ratio |
| `equity.risk` | `data_hub` `risk.events` | risk_high / risk_mid |
| `industry.prosperity` | `ak_data.edb` PPI 分项 / PMI（代理口径） | prosperity_delta |
| `industry.flow` | `ak_data.edb.get_dataset("CN.MARKET.INDUSTRY.FLOW")` | net_amount / net_ratio / rank |
| `industry.valuation` | `data_hub` 申万估值 `sw_index_valuation` | pe_pct |
| `industry.policy` | `data_hub` `policy.events` | policy_hits / policy_recent |
| `industry.ranking` | 申万行业指数日线 + 中证全A `000985.CSI`（`CN.MARKET.INDEX.DAILY`） | excess_return |

用法
----
```python
from multi_agent.integrations import market_data
market_data.register(runtime)                        # 挂 equity/industry 九个动作
ev = market_data.equity_technical("600519.SH")        # {"metrics","missing","source","asof","window"}
ev = market_data.evidence(cause, fetched)             # 按原因要的 key 裁一刀，喂给 adjudicate.judge
```
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import akdb

HUB_DB_ENV = ("DB_PATH", "DB_Path", "DATAHUB_DB_PATH")
DEFAULT_DB = Path.home() / ".local" / "share" / "datahub" / "datahub.db"

#: 各动作负责的指标（取数失败时按这张表把 key 全丢进 missing）
KEYS = {
    "equity.fundamental": ["revenue_growth", "roe", "gross_profitability"],
    "equity.technical": ["ma40_above_ma160", "ret20", "vol_ratio"],
    "equity.flow": ["main_net", "main_net_ratio"],
    "equity.risk": ["risk_high", "risk_mid"],
    "industry.prosperity": ["prosperity_delta"],
    "industry.flow": ["net_amount", "net_ratio", "rank"],
    "industry.valuation": ["pe_pct"],
    "industry.policy": ["policy_hits", "policy_recent"],
    "industry.ranking": ["excess_return"],
    "equity.momentum": ["mom_ret20", "mom_ret5", "mom_drawdown", "mom_overheat"],
    "industry.momentum": ["mom_ret20", "mom_ret5", "mom_drawdown", "mom_overheat"],
}

#: 行业名 → 景气代理序列（PPI 分项, PMI）。**都是代理口径，不是该行业专项指标**
PROSPERITY_PROXY: Dict[str, Tuple[str, str]] = {
    "煤炭": ("CN.PPI.IND.COAL.YOY", "CN.PMI.MFG"),
    "钢铁": ("CN.PPI.IND.FERROUS.YOY", "CN.PMI.MFG"),
    "有色": ("CN.PPI.IND.NONFERROUS.YOY", "CN.PMI.MFG"),
    "化工": ("CN.PPI.IND.CHEM.YOY", "CN.PMI.MFG"),
    "石油": ("CN.PPI.IND.OILGAS.YOY", "CN.PMI.MFG"),
    "建材": ("CN.PPI.IND.NONMETAL.YOY", "CN.PMI.MFG"),
}
PROSPERITY_DEFAULT = ("CN.PPI.PROC.YOY", "CN.PMI.NEW.ORDER")


# ---------------------------------------------------------------- 基建
def _env(name: str) -> Optional[str]:
    """读环境变量；空串按没设处理（否则会把 '' 当路径）。"""
    v = os.environ.get(name)
    return v.strip() if isinstance(v, str) and v.strip() else None


def _hub_api():
    """进程内加载 DataHub 的 `api.py`（复用 datahub_gateway 的路径解析）；没有就 None。"""
    try:
        from .datahub_gateway import load_api
        return load_api()
    except Exception:                     # noqa: BLE001 - 缺仓/缺文件都不该打断裁决
        return None


def _db_file() -> Path:
    for k in HUB_DB_ENV:
        v = _env(k)
        if v:
            return Path(os.path.expanduser(v))
    api = _hub_api()
    if api is not None:
        try:
            return Path(api.db_path())
        except Exception:                 # noqa: BLE001
            pass
    return DEFAULT_DB


def _hub_rows(data_type: str, key: str) -> List[Tuple[str, str, Dict[str, Any]]]:
    """从统一库 `hub_points` 按 `data_type × series_key 前缀` 取历史（只读）。

    返回 `[(series_key, YYYYMMDD, payload), …]` 按日期升序；库/表/标的缺失一律
    返回空列表（调用方据此进 missing，不猜）。
    """
    db = _db_file()
    if not db.exists():
        return []
    try:
        # 只读打开外部库：AK-DBman 走 mode=ro + PRAGMA query_only，不给写的机会
        con = akdb.connect(str(db), akdb.ENV_MARKET, read_only=True)
    except sqlite3.Error:
        return []
    try:
        raw = con.execute(
            "select series_key, obs_date, payload from hub_points "
            "where data_type=? and series_key like ? order by obs_date",
            (data_type, f"{key}%")).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out: List[Tuple[str, str, Dict[str, Any]]] = []
    for k, d, p in raw:
        try:
            payload = json.loads(p or "{}")
        except (TypeError, ValueError):
            continue
        out.append((str(k), _day(d), payload))
    return out


def _day(value: Any) -> str:
    s = str(value or "").strip().replace("-", "").replace("/", "")
    return s[:8] if re.match(r"^\d{8}$", s[:8]) else ""


def _num(value: Any) -> Optional[float]:
    """转 float；None / NaN / 非数一律 None（→ missing，不当 0）。"""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _ok(metrics: Dict[str, Any], missing: Sequence[str], *, source: str,
        asof: Optional[str], window: str, note: str = "") -> Dict[str, Any]:
    got = {k: v for k, v in metrics.items() if v is not None}
    out: Dict[str, Any] = {"metrics": got,
                           "missing": sorted({m for m in missing if m not in got}),
                           "source": source, "asof": asof, "window": window}
    if note:
        out["note"] = note
    return out


def _envelope(action: str, *, source: str, window: str, note: str = "") -> Dict[str, Any]:
    """一条也没取到时的统一返回：该票的 key 全进 missing。"""
    return _ok({}, KEYS[action], source=source, asof=None, window=window, note=note)


def _unique_key(rows: Sequence[Tuple[str, str, Dict[str, Any]]], code: str) -> str:
    """把 `600519` / `600519.SH` 归一：精确命中优先，其次唯一前缀命中。"""
    keys = {r[0] for r in rows}
    if code in keys:
        return code
    cand = sorted(k for k in keys if k.startswith(code))
    return cand[0] if len(cand) == 1 else ""


def _tail(rows: List[Tuple[str, str, Dict[str, Any]]], n: int):
    return rows[-n:] if n else rows


# ---------------------------------------------------------------- equity
def equity_fundamental(code: str, *, window: str = "近8个季度（PIT 日频）",
                       asof: Optional[str] = None, **_: Any) -> Dict[str, Any]:
    """财务 PIT 日频面板：取最后一行，给 revenue_growth / roe / gross_profitability。"""
    try:
        import pandas as pd                                    # noqa: F401 - 面板依赖
        from ak_data.factors import fundamental as F
    except Exception:                                          # noqa: BLE001
        return _envelope("equity.fundamental",
                         source="ak_data.factors.fundamental（未安装/未在 sys.path）",
                         window=window, note="惰性 import 失败，未取数")
    if not code:
        return _envelope("equity.fundamental", source="ak_data.factors.fundamental",
                         window=window, note="票据没给 code")
    try:
        end = _day(asof)
        if end:
            end_ts = pd.Timestamp(year=int(end[:4]), month=int(end[4:6]), day=int(end[6:]))
        else:
            end_ts = pd.Timestamp.today().normalize()
        idx = pd.bdate_range(end=end_ts, periods=8)
        panel = F.build_fundamental_panel([code], idx)
    except Exception as e:                                     # noqa: BLE001
        return _envelope("equity.fundamental",
                         source="ak_data.factors.fundamental.build_fundamental_panel",
                         window=window, note=f"{type(e).__name__}: {e}")

    metrics: Dict[str, Any] = {}
    for col, key in (("fund:revenue_growth", "revenue_growth"), ("fund:roe", "roe"),
                     ("fund:gross_profitability", "gross_profitability")):
        df = (panel or {}).get(col)
        val = None
        if df is not None and len(df) and code in df.columns:
            series = df[code].dropna()
            val = _num(series.iloc[-1]) if len(series) else None
        metrics[key] = val
    # 票据口径（planner 的 accept key）用 `rev_growth`，与 revenue_growth 同值
    metrics["rev_growth"] = metrics.get("revenue_growth")
    last = None
    for col in ("fund:revenue_growth", "fund:roe"):
        df = (panel or {}).get(col)
        if df is not None and len(df):
            last = _day(df.index[-1])
            if last:
                break
    return _ok(metrics, [k for k, v in metrics.items() if v is None],
               source="ak_data.factors.fundamental.build_fundamental_panel（TuShare PIT）",
               asof=last, window=window)


def equity_technical(code: str, *, window: str = "60个交易日",
                     asof: Optional[str] = None, **_: Any) -> Dict[str, Any]:
    """日线 → 均线关系 / 20 日动量 / 量能比；bar 数不够就缺那个指标，不外推。

    `asof` 给了就**只用到截止日为止的 bar**：回测/历史复盘不该用到未来的日线。
    （以前这个参数落在 `**_` 里被吞掉，传了等于没传——同一份 as_of 在
    `equity_fundamental` 是生效的，在 technical 不生效，调用方无从发现。）
    """
    rows = _hub_rows("stock_daily", code) if code else []
    if not rows:
        return _envelope("equity.technical",
                         source="data_hub hub_points:stock_daily（本地库无该标的）",
                         window=window, note="日线取不到（表/标的缺失）")
    key = _unique_key(rows, code)
    rows = [r for r in rows if r[0] == key]
    end = _day(asof)
    if end:
        rows = [r for r in rows if _day(r[1]) <= end]
        if not rows:
            return _envelope("equity.technical",
                             source="data_hub hub_points:stock_daily（本地库无该标的）",
                             window=window,
                             note=f"截止日 {end} 之前没有日线（库内只有更晚的数据）")
    rows = _tail(rows, 240)
    closes = [_num(p.get("close")) for _, _, p in rows]
    vols = [_num(p.get("vol")) for _, _, p in rows]
    dates = [d for _, d, _ in rows]
    n = len(rows)

    metrics: Dict[str, Any] = {}
    ma40 = sum(closes[-40:]) / 40 if n >= 40 and all(c is not None for c in closes[-40:]) else None
    ma160 = (sum(closes[-160:]) / 160
             if n >= 160 and all(c is not None for c in closes[-160:]) else None)
    metrics["ma40_above_ma160"] = (ma40 > ma160) if (ma40 is not None and ma160 is not None) else None
    metrics["ret20"] = (round((closes[-1] / closes[-21] - 1) * 100, 2)
                        if n >= 21 and closes[-1] and closes[-21] else None)
    v5 = [v for v in vols[-5:] if v is not None]
    v20 = [v for v in vols[-20:] if v is not None]
    if len(v5) == 5 and len(v20) >= 15 and sum(v20) > 0:
        metrics["vol_ratio"] = round(sum(v5) / 5 / (sum(v20) / len(v20)), 3)
    else:
        metrics["vol_ratio"] = None

    missing = [k for k, v in metrics.items() if v is None]
    note = ""
    if "ma40_above_ma160" in missing:
        note = f"只有 {n} 根日线，算不出 MA40/MA160（需要 160 根）"
    return _ok(metrics, missing,
               source=f"data_hub hub_points:stock_daily（{key or code}，api.query('micro.stock') 同源）",
               asof=dates[-1] if dates else None,
               window=f"{dates[0]}~{dates[-1]}（{n}根，取最近60/240根）", note=note)


def _ensure_long_history(data_type: str, code: str, min_bars: int,
                         rows: Sequence[Tuple[str, str, Dict[str, Any]]]
                         ) -> Tuple[List[Tuple[str, str, Dict[str, Any]]], str]:
    """库内历史不够时，阻塞向采集器补区间数据；补到就用，补不到才承认缺。

    为什么必须在这里补：`sw_index_daily` / `stock_daily` 的落库保留期是 60 天
    （`core/persist.py: RETENTION_STOCK`），库里永远只有 40 来根，靠落库攒不出
    60 日分位需要的 250 根。采集器本身支持区间取（申万 10 年、tushare 从 1990），
    所以缺数不是"源没有"，而是"没去取"——这里补上，取完再算，不让上层拿到一
    个假的"不过热"。返回 `(rows, note)`，note 如实写补没补、成没成。
    """
    if len(rows) >= min_bars:
        return list(rows), ""
    span = max(400, min_bars * 2 + 60)
    start = (date.today() - timedelta(days=span)).strftime("%Y%m%d")
    if data_type != "sw_index_daily":
        return list(rows), f"库内仅 {len(rows)} 行 < {min_bars}，{data_type} 暂无补数入口"
    try:
        from data_hub.collectors.stocks.sw_index_daily import fetch_sw_index_daily
        df = fetch_sw_index_daily(code=code, start_date=start)
    except Exception as e:                                    # noqa: BLE001
        return list(rows), f"库内仅 {len(rows)} 行 < {min_bars}，补数失败（{type(e).__name__}: {e}）"
    if df is None or not len(df):
        return list(rows), f"库内仅 {len(rows)} 行 < {min_bars}，补数返回空"
    merged = {(r[0], r[1]): r for r in rows}
    for _, r in df.iterrows():
        d = _day(r.get("trade_date"))
        if not d:
            continue
        payload = {k: _num(r.get(k)) for k in ("open", "high", "low", "close", "vol", "amount")}
        if payload.get("close") is None:
            continue
        merged[(code, d)] = (code, d, payload)
    out = [merged[k] for k in sorted(merged)]
    src = df.attrs.get("source") or "collector"
    return out, f"库内仅 {len(rows)} 行 → 已向采集器补数（{src}，合计 {len(out)} 行）"


def _momentum_metrics(closes: Sequence[Optional[float]]) -> Dict[str, Any]:
    """动量温度四件套：20日/5日动量、距区间高点回撤、是否"涨太快已回落"。

    `mom_overheat` 只在两个前提都算得出时才给 0/1：20 日动量处于自身历史
    前 15%（`mom_ret20_pct > 0.85`）**且** 已从高点回落超 6%。缺任一项就给
    None（进 missing → 该票 UNJUDGEABLE），不默认判"不过热"。
    """
    cl = [c for c in closes if c is not None]
    n = len(cl)
    m: Dict[str, Any] = {"mom_ret20": None, "mom_ret5": None,
                         "mom_drawdown": None, "mom_overheat": None}
    if n >= 21 and cl[-21]:
        m["mom_ret20"] = round((cl[-1] / cl[-21] - 1) * 100, 2)
    if n >= 6 and cl[-6]:
        m["mom_ret5"] = round((cl[-1] / cl[-6] - 1) * 100, 2)
    if n >= 2:
        m["mom_drawdown"] = round((cl[-1] / max(cl[-60:]) - 1) * 100, 2)
    if n >= 60:
        hist = []
        for i in range(21, n + 1):
            base = cl[i - 21]
            if base:
                hist.append(cl[i - 1] / base - 1)
        if hist:
            cur = hist[-1]
            tail = hist[-250:]
            pct = round(sum(1 for x in tail if x <= cur) / len(tail), 3)
            m["mom_ret20_pct"] = pct
            if m["mom_drawdown"] is not None:
                m["mom_overheat"] = 1 if (pct > 0.85 and m["mom_drawdown"] < -6) else 0
    # 历史不足 60 根时算不出分位：留 None（进 missing），由调用方**先补数再重算**。
    # 降级成绝对阈值等于把"没取到"说成"不过热"，是要避免的假通过。
    return m


def equity_momentum(code: str, *, window: str = "60个交易日（含20日分位）",
                    **_: Any) -> Dict[str, Any]:
    """个股动量温度：涨得多不多、是不是已经从高点回落（科创50 式透支）。"""
    rows = _hub_rows("stock_daily", code) if code else []
    if not rows:
        return _envelope("equity.momentum",
                         source="data_hub hub_points:stock_daily（本地库无该标的）",
                         window=window, note="日线取不到（表/标的缺失）")
    key = _unique_key(rows, code)
    rows = [r for r in rows if r[0] == key]
    rows = _tail(rows, 250)
    dates = [d for _, d, _ in rows]
    closes = [_num(p.get("close")) for _, _, p in rows]
    m = _momentum_metrics(closes)
    missing = [k for k, v in m.items() if v is None]
    return _ok(m, missing,
               source=f"data_hub hub_points:stock_daily（{key or code}）",
               asof=dates[-1] if dates else None,
               window=f"{dates[0]}~{dates[-1]}（{len(rows)}根）",
               note="mom_overheat=1：20日动量处自身历史前15% 且已从高点回落超6%")


def industry_momentum(industry: str, *, asof: Optional[str] = None,
                      window: str = "60个交易日（含20日分位）", **_: Any) -> Dict[str, Any]:
    """行业动量温度：与个股同口径，用于识别"涨最快、已开始回撤"的行业。"""
    code = _sw_code(industry)
    if not code:
        return _envelope("industry.momentum", source="data_hub sw_index_daily",
                         window=window, note=f"行业「{industry}」没映射到申万代码")
    rows, fetch_note = _ensure_long_history("sw_index_daily", code, 250,
                                            _hub_rows("sw_index_daily", code))
    key = _unique_key(rows, code)
    rows = [r for r in rows if r[0] == key]      # 同一指数可能有 801120 与 801120.SI 两套键，混用会造出假跳变
    closes = {d: _num(p.get("close")) for _, d, p in rows}
    seq = [(d, closes[d]) for d in sorted(closes) if closes[d] is not None]
    if len(seq) < 25:
        return _envelope("industry.momentum",
                         source=f"data_hub hub_points:sw_index_daily（{code}）",
                         window=window,
                         note=f"补数后仍只有 {len(seq)} 根日线，算不出动量"
                              + (f"；{fetch_note}" if fetch_note else ""))
    seq = seq[-250:]
    dates = [d for d, _ in seq]
    m = _momentum_metrics([c for _, c in seq])
    missing = [k for k, v in m.items() if v is None]
    return _ok(m, missing,
               source=f"data_hub hub_points:sw_index_daily（{code}）",
               asof=dates[-1], window=f"{dates[0]}~{dates[-1]}（{len(seq)}根）",
               note="mom_overheat=1：20日动量处自身历史前15% 且已从高点回落超6%"
                     + (f"；{fetch_note}" if fetch_note else ""))


def _market_db():
    """只读连接 DataHub 统一库（绕开机器上可能指向旧副本的 editable 安装）。"""
    try:
        from data_hub.core.dbpath import DB_PATH as _DB
    except Exception:                                          # noqa: BLE001
        _DB = os.path.join(os.path.expanduser("~"), ".local", "share",
                           "datahub", "datahub.db")
    return akdb.connect(str(_DB), akdb.ENV_MARKET, read_only=True)


def _table_exists(name: str) -> bool:
    try:
        con = _market_db()
        try:
            return bool(con.execute(
                "select 1 from sqlite_master where type='table' and name=?", (name,)
            ).fetchone())
        finally:
            con.close()
    except sqlite3.Error:
        return False


def equity_flow(code: str, *, trade_date: Optional[str] = None,
                window: str = "最近1个交易日", **_: Any) -> Dict[str, Any]:
    """个股资金流：直读 `moneyflow` 表（表在但无该日 → 缺，不拿涨跌幅反推）。"""
    day = _day(trade_date)
    rows: List[Tuple[str, str, Dict[str, Any]]] = []
    try:
        con = _market_db()
        try:
            raw = con.execute(
                "select trade_date, ts_code, main_net, main_net_ratio, caliber, source "
                "from moneyflow where ts_code like ?", (f"{code}%",)).fetchall()
        finally:
            con.close()
        rows = [(str(r[1]), _day(r[0]),
                 {"main_net": r[2], "main_net_ratio": r[3],
                  "caliber": r[4], "source": r[5]}) for r in raw]
    except sqlite3.Error:
        rows = []
    if not rows:
        rows = _hub_rows("micro.moneyflow", code) or _hub_rows("stock_moneyflow", code)
    if not rows:
        return _envelope("equity.flow", source="data_hub moneyflow 表（未落库）",
                         window=window, note="moneyflow 表不存在或无记录，main_net 取不到")
    picked = [r for r in rows if not day or r[1] <= day]
    if not picked:
        return _envelope("equity.flow", source="data_hub moneyflow 表",
                         window=window, note=f"截至 {day} 无记录")
    key, asof, payload = picked[-1]
    net = _num(payload.get("main_net"))
    caliber = str(payload.get("caliber") or "")
    unit = 1e4 if caliber.startswith("tushare") else 1.0    # TuShare 金额列单位是万元
    metrics = {"main_net": None if net is None else round(net * unit, 2),
               "main_net_ratio": _num(payload.get("main_net_ratio"))}
    return _ok(metrics, [k for k, v in metrics.items() if v is None],
               source=f"data_hub moneyflow 表（{payload.get('source') or '—'}，{caliber or '—'}）",
               asof=asof, window=f"{asof}（单日）",
               note="tushare 口径按万元×1e4 折元" if caliber.startswith("tushare") else "")


def equity_risk(code: str, *, since: Optional[str] = None,
                window: str = "近90天", **_: Any) -> Dict[str, Any]:
    """公告风险计数：直读 `announcement_risk` 表。表在但 0 条 → risk_high=0（可判）。"""
    start = _day(since)
    has_table = _table_exists("announcement_risk")
    rows: List[Tuple[str, str, Dict[str, Any]]] = []
    if has_table:
        try:
            con = _market_db()
            try:
                raw = con.execute(
                    "select trade_date, ts_code, risk_level from announcement_risk "
                    "where ts_code like ?", (f"{code}%",)).fetchall()
            finally:
                con.close()
            rows = [(str(r[1]), _day(r[0]), {"level": r[2]}) for r in raw]
        except sqlite3.Error:
            has_table = False
    if not rows:
        rows = _hub_rows("risk.events", code) or _hub_rows("risk_events", code)
    if not rows and not has_table:
        return _envelope("equity.risk", source="data_hub announcement_risk 表（未落库）",
                         window=window, note="风险事件表不存在，不能据此说'无风险'")
    picked = [r for r in rows if not start or r[1] >= start]
    high = sum(1 for _, _, p in picked if str(p.get("level") or "").lower() in ("high", "高"))
    mid = sum(1 for _, _, p in picked if str(p.get("level") or "").lower() in ("mid", "中"))
    span = f"{start or (picked[0][1] if picked else '')}~{picked[-1][1] if picked else ''}"
    return _ok({"risk_high": high, "risk_mid": mid}, [],
               source="data_hub announcement_risk 表", asof=picked[-1][1] if picked else None,
               window=f"{span}（{len(picked)}条事件）")


# ---------------------------------------------------------------- industry
def _sw_code(industry: str) -> Optional[str]:
    """行业名 → 申万代码（从本地 `sw_index_valuation` 的 sw_name 反查）。"""
    if not industry:
        return None
    rows = _hub_rows("sw_index_valuation", "")
    mapping: Dict[str, str] = {}
    for key, _, payload in rows:
        name = str(payload.get("sw_name") or "").strip()
        if key and name:
            mapping.setdefault(name, key)
    if industry in mapping:
        return mapping[industry]
    cand = sorted({code for name, code in mapping.items() if industry in name or name in industry})
    return cand[0] if len(cand) == 1 else None


def industry_prosperity(industry: str, *, window: str = "近13个月（同比口径）",
                        **_kw: Any) -> Dict[str, Any]:
    """景气代理：PPI 分项同比 + PMI 的边际变化（**代理口径，不是行业专项**）。"""
    try:
        from ak_data import edb
    except Exception:                                          # noqa: BLE001
        return _envelope("industry.prosperity",
                         source="ak_data.edb（未安装/未在 sys.path）",
                         window=window, note="惰性 import 失败，未取数")
    ppi_sid, pmi_sid = PROSPERITY_DEFAULT
    for name, (p, m) in PROSPERITY_PROXY.items():
        if name in (industry or ""):
            ppi_sid, pmi_sid = p, m
            break
    try:
        res = edb.get_series_result(ppi_sid)
        df = res.get("data")
    except Exception as e:                                     # noqa: BLE001
        return _envelope("industry.prosperity", source=f"ak_data.edb {ppi_sid}",
                         window=window, note=f"{type(e).__name__}: {e}")
    if df is None or not len(df):
        return _envelope("industry.prosperity", source=f"ak_data.edb {ppi_sid}",
                         window=window, note=f"{ppi_sid} 无有效行")
    vals = [_num(v) for v in df["value"].tolist()]
    vals = [v for v in vals if v is not None]
    if len(vals) < 13:
        return _envelope("industry.prosperity", source=f"ak_data.edb {ppi_sid}",
                         window=window, note=f"只有 {len(vals)} 期，同比变化需 ≥13 期")
    delta = round(vals[-1] - vals[-13], 2)
    metrics: Dict[str, Any] = {"prosperity_delta": delta,
                               "ppi_yoy": round(vals[-1], 2),
                               "ppi_yoy_prev_year": round(vals[-13], 2)}
    try:
        pmi = edb.get_series_result(pmi_sid).get("data")
        if pmi is not None and len(pmi):
            series = [_num(v) for v in pmi["value"].tolist()]
            series = [v for v in series if v is not None]
            if series:
                metrics["pmi"] = round(series[-1], 2)
    except Exception:                                          # noqa: BLE001 - PMI 是加分项
        pass
    last = _day(df["date"].iloc[-1]) if "date" in df.columns else _day(res.get("latest_date"))
    return _ok(metrics, [k for k, v in metrics.items() if v is None],
               source=f"ak_data.edb {ppi_sid}+{pmi_sid}（代理口径，非行业专项）",
               asof=last, window=f"{_day(df['date'].iloc[-13])}~{last}（同比边际）"
               if "date" in df.columns else window,
               note="prosperity_delta = 最新 PPI 同比 − 去年同期 PPI 同比（pp）")


def _industry_flow_frame(trade_date: str):
    """取行业资金流单日横截面（ak_data.edb 数据集）；失败抛异常由调用方兜。"""
    from ak_data import edb
    res = edb.get_dataset_result("CN.MARKET.INDUSTRY.FLOW", trade_date=trade_date)
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "CN.MARKET.INDUSTRY.FLOW 取数失败"))
    return res.get("data"), str(res.get("source") or "ak_data.edb")


def industry_flow(industry: str, *, trade_date: Optional[str] = None,
                  window: str = "最近1个交易日", **_: Any) -> Dict[str, Any]:
    """行业资金流单日横截面 → net_amount / net_ratio / rank（同花顺/东财口径）。"""
    try:
        from ak_data import edb  # noqa: F401  # 仅探测可用性，实际取数在 _industry_flow_frame
    except Exception:                                                 # noqa: BLE001
        return _envelope("industry.flow",
                         source="ak_data.edb.get_dataset('CN.MARKET.INDUSTRY.FLOW')"
                                "（未安装/未在 sys.path）",
                         window=window, note="惰性 import 失败，未取数")
    day = _day(trade_date)
    if not day:
        return _envelope("industry.flow",
                         source="ak_data.edb CN.MARKET.INDUSTRY.FLOW",
                         window=window, note="票据没给 trade_date")
    last_err, hard_errs = "", 0
    for back in range(0, 11):                     # 非交易日/当日未更新时往前找，最多 10 天
        try:
            d = (date(int(day[:4]), int(day[4:6]), int(day[6:])) - timedelta(days=back))
        except ValueError:
            break
        td = d.strftime("%Y%m%d")
        try:
            df, src = _industry_flow_frame(td)
        except Exception as e:                                        # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
            hard_errs += 1
            if hard_errs >= 2:                    # 同一个异常重复出现，往前找也没新东西
                break
            continue
        if df is None or not len(df):
            last_err = f"{td} 返回空表"
            continue
        names = [str(x) for x in df["industry"].tolist()]
        hit = [x for x in names if x == industry]
        if not hit:
            hit = [x for x in names if industry and (industry in x or x in industry)]
        if not hit:
            last_err = f"{td} 的 {len(names)} 个行业里没有「{industry}」"
            continue
        row = df[df["industry"] == hit[0]].iloc[0].to_dict()
        net = _num(row.get("net_amount"))
        metrics = {"net_amount": None if net is None else round(net / 1e8, 2),   # 元 → 亿元
                   "net_ratio": _num(row.get("net_ratio")),
                   "rank": _num(row.get("rank"))}
        n_ind = len(df)
        return _ok(metrics, ["net_ratio"] if metrics["net_ratio"] is None else [],
                   source=f"ak_data.edb CN.MARKET.INDUSTRY.FLOW（{src}）",
                   asof=td, window=f"{td}（单日横截面，{n_ind} 个行业）",
                   note=("net_amount 单位元，已折算亿元；net_ratio 该源为空，"
                         "不用它当判据" if metrics["net_ratio"] is None else ""))
    return _envelope("industry.flow",
                     source="ak_data.edb CN.MARKET.INDUSTRY.FLOW",
                     window=window, note=f"近 11 天内没取到该行业：{last_err}")


def industry_valuation(industry: str, *, window: str = "近3年分位",
                       **_: Any) -> Dict[str, Any]:
    """申万行业 PE 的历史分位（本地 `sw_index_valuation`，tushare sw_daily 口径）。"""
    code = _sw_code(industry)
    if not code:
        return _envelope("industry.valuation",
                         source="data_hub hub_points:sw_index_valuation（本地库）",
                         window=window, note=f"行业「{industry}」没映射到申万代码")
    rows = _hub_rows("sw_index_valuation", code)
    pes = [(d, _num(p.get("pe"))) for _, d, p in rows]
    pes = [(d, v) for d, v in pes if v is not None and d]
    if len(pes) < 60:
        return _envelope("industry.valuation",
                         source=f"data_hub hub_points:sw_index_valuation（{code}）",
                         window=window, note=f"只有 {len(pes)} 个 PE 点，分位不可靠（需 ≥60）")
    latest_day, latest = pes[-1]
    pct = 100.0 * sum(1 for _, v in pes if v <= latest) / len(pes)
    metrics = {"pe_pct": round(pct, 1), "pe": round(latest, 2)}
    return _ok(metrics, [],
               source=f"data_hub hub_points:sw_index_valuation（{code}，tushare sw_daily）",
               asof=latest_day,
               window=f"{pes[0][0]}~{latest_day}（{len(pes)}个交易日，PE 分位）")


# 政策事件按申万一级行业打标（collector 的分类器口径），而票据常问二级/概念名。
# 这里显式给出对照，避免「问半导体、表里是电子」被误判成没数据。
_POLICY_IND_ALIASES = {
    "半导体": ("电子", "集成电路", "半导体"),
    "集成电路": ("电子", "集成电路", "半导体"),
    "消费电子": ("电子",),
    "光伏": ("电力设备", "新能源", "光伏"),
    "储能": ("电力设备", "储能", "新能源"),
    "新能源": ("电力设备", "新能源", "公用事业"),
    "锂电池": ("电力设备", "有色金属", "锂电"),
    "军工": ("国防军工", "军工"),
    "白酒": ("食品饮料", "白酒"),
}


def _policy_alias_set(industry: str) -> set:
    name = str(industry or "").strip()
    aliases = {name}
    aliases.update(_POLICY_IND_ALIASES.get(name, ()))
    return {a for a in aliases if a}


def _policy_key(row: Dict[str, Any]) -> str:
    inds = row.get("industries")
    if isinstance(inds, list):
        return str((inds or [""])[0])
    return str(inds or "")


def _policy_rows_since(start: Optional[str]) -> Tuple[List[Tuple[str, str, Dict[str, Any]]], bool]:
    """取 `policy_events` 表；返回 (rows, 表是否存在)。

    这里**直读只读库文件**，不经 `import data_hub.collectors...`：
    机器上可能通过 editable 安装指向另一份 data_hub 副本（缺该模块），
    包导入会被 meta_path 抢先，`sys.path.insert(0, ...)` 压不过去。
    直查同一个 DB 文件既绕开版本差异，也符合 DataHub 的「只读门面」口径。

    单独成函数是为了可测：测试直接替换它，不必装 data_hub。
    """
    try:
        from data_hub.core.dbpath import DB_PATH as _DB   # 旧副本也有该常量，路径一致
    except Exception:  # noqa: BLE001
        _DB = os.path.join(os.path.expanduser("~"), ".local", "share",
                           "datahub", "datahub.db")
    try:
        con = akdb.connect(str(_DB), akdb.ENV_MARKET, read_only=True)
        try:
            raw = con.execute(
                "select pub_date, industries, title, agency, url from policy_events"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:            # 表不存在 / 库不存在
        return [], False
    out: List[Tuple[str, str, Dict[str, Any]]] = []
    for pub, inds, title, agency, url in raw:
        if isinstance(inds, str):
            try:
                inds = json.loads(inds)
            except ValueError:
                inds = []
        out.append((str((inds or [""])[0]) if isinstance(inds, list) else str(inds or ""),
                    _day(pub),
                    {"pub_date": pub, "industries": inds, "title": title,
                     "agency": agency, "url": url}))
    return out, True


def industry_policy(industry: str, *, since: Optional[str] = None,
                    window: str = "近180天", **_: Any) -> Dict[str, Any]:
    """政策事件计数（`policy_events` 表，collector 落库）。

    两条口径区别（关键）：
    - **表存在但该行业零命中 → policy_hits=0，可判**（是"没政策"，不是"没数据"）
    - **表不存在/读不到 → missing**（缺数，走 UNJUDGEABLE）
    匹配用「申万一级 + 别名 + 标题字面」三者任一命中，兼容票据问二级行业名。
    """
    start = _day(since)
    aliases = _policy_alias_set(industry)
    source = "data_hub policy_events 表"
    rows, table_exists = _policy_rows_since(start)
    if not rows:
        rows = _hub_rows("policy.events", industry) or _hub_rows("policy_events", industry)
        table_exists = table_exists or bool(rows)

    if not rows:
        rows = _hub_rows("policy.events", industry) or _hub_rows("policy_events", industry)
        table_exists = table_exists or bool(rows)

    picked: List[Tuple[str, str, Dict[str, Any]]] = []
    for key, day, payload in rows:
        if start and day and day < start:
            continue
        inds = payload.get("industries")
        inds = inds if isinstance(inds, list) else ([inds] if inds else [])
        title = str(payload.get("title") or "")
        if aliases & {str(x) for x in inds} or any(a and a in title for a in aliases):
            picked.append((key, day, payload))

    label = "/".join(sorted(aliases))
    if not picked:
        if not table_exists:
            return _envelope("industry.policy", source=source,
                             window=window, note="policy 表不存在且 hub_points 无政策数据")
        return _ok({"policy_hits": 0, "policy_recent": None}, [],
                   source=f"{source}（按 {label} 匹配）", asof=None, window=window,
                   note="表已落库，但该行业在窗口内 0 条")

    metrics = {"policy_hits": len(picked), "policy_recent": picked[-1][1] or None}
    return _ok(metrics, [],
               source=f"{source}（按 {label} 匹配）",
               asof=picked[-1][1] or None,
               window=f"{picked[0][1] or ''}~{picked[-1][1] or ''}（{len(picked)}条）")


def _bench_close(asof: Optional[str], days: int = 400) -> Tuple[Dict[str, float], str]:
    """中证全A（000985.CSI）收盘序列：`CN.MARKET.INDEX.DAILY`（多标的区间）。"""
    end = _day(asof) or date.today().strftime("%Y%m%d")
    start = (date(int(end[:4]), int(end[4:6]), int(end[6:])) - timedelta(days=days)
             ).strftime("%Y%m%d")
    from ak_data import edb
    res = edb.get_dataset_result("CN.MARKET.INDEX.DAILY", codes="000985.CSI",
                                 start_date=start, end_date=end)
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "CN.MARKET.INDEX.DAILY 取数失败"))
    df = res.get("data")
    if df is None or not len(df):
        raise RuntimeError("000985.CSI 返回空表")
    out: Dict[str, float] = {}
    for _, r in df.iterrows():
        d = _day(r.get("trade_date"))
        c = _num(r.get("close"))
        if d and c is not None:
            out[d] = c
    return out, str(res.get("source") or "ak_data.edb")


def industry_ranking(industry: str, *, asof: Optional[str] = None, window: str = "近20个交易日",
                     **_: Any) -> Dict[str, Any]:
    """行业指数 vs 中证全A（000985）的区间超额；两条序列对齐到共同末日才算。"""
    n = 20
    m = re.search(r"(\d+)\s*个?交易日", window or "")
    if m:
        n = max(1, int(m.group(1)))
    code = _sw_code(industry)
    if not code:
        return _envelope("industry.ranking",
                         source="data_hub sw_index_daily + ak_data 000985.CSI",
                         window=window, note=f"行业「{industry}」没映射到申万代码")
    rows, fetch_note = _ensure_long_history("sw_index_daily", code, max(n + 1, 60),
                                            _hub_rows("sw_index_daily", code))
    key = _unique_key(rows, code)
    rows = [r for r in rows if r[0] == key]      # 同上：两套键混用会造出假超额
    ind = {d: _num(p.get("close")) for _, d, p in rows}
    ind = {d: c for d, c in ind.items() if c is not None and d}
    if len(ind) < n + 1:
        return _envelope("industry.ranking",
                         source=f"data_hub hub_points:sw_index_daily（{code}）",
                         window=window,
                         note=f"补数后仍只有 {len(ind)} 根日线，算不出 {n} 日超额"
                              + (f"；{fetch_note}" if fetch_note else ""))
    try:
        bench, bsrc = _bench_close(asof)
    except Exception as e:                                     # noqa: BLE001
        return _envelope("industry.ranking",
                         source="ak_data.edb CN.MARKET.INDEX.DAILY（000985.CSI）",
                         window=window, note=f"{type(e).__name__}: {e}")
    common = sorted(set(ind) & set(bench))
    if len(common) < n + 1:
        return _envelope("industry.ranking",
                         source="data_hub sw_index_daily + ak_data 000985.CSI",
                         window=window,
                         note=f"行业与基准只有 {len(common)} 个共同交易日，不足 {n + 1}")
    win = common[-(n + 1):]
    ind_ret = (ind[win[-1]] / ind[win[0]] - 1) * 100
    bench_ret = (bench[win[-1]] / bench[win[0]] - 1) * 100
    metrics = {"excess_return": round(ind_ret - bench_ret, 2),
               "industry_return": round(ind_ret, 2),
               "bench_return": round(bench_ret, 2)}
    return _ok(metrics, [],
               source=f"data_hub hub_points:sw_index_daily（{code}）+ "
                      f"ak_data.edb CN.MARKET.INDEX.DAILY（000985.CSI，{bsrc}）",
               asof=win[-1],
               window=f"{win[0]}~{win[-1]}（{n}个交易日，对齐到共同末日 {win[-1]}）",
               note="行业末日若早于基准末日，超额按共同末日算，不外推"
                     + (f"；{fetch_note}" if fetch_note else ""))


# ---------------------------------------------------------------- 派活与注册
HANDLERS = {
    ("equity", "fundamental"): equity_fundamental,
    ("equity", "technical"): equity_technical,
    ("equity", "flow"): equity_flow,
    ("equity", "risk"): equity_risk,
    ("industry", "prosperity"): industry_prosperity,
    ("industry", "flow"): industry_flow,
    ("industry", "valuation"): industry_valuation,
    ("industry", "policy"): industry_policy,
    ("industry", "ranking"): industry_ranking,
    ("equity", "momentum"): equity_momentum,
    ("industry", "momentum"): industry_momentum,
}


def _dispatch(cap: str, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    fn = HANDLERS[(cap, action)]
    p = dict(params or {})
    p.pop("goal", None)                        # goal 是叙述，不是取数参数
    if cap == "equity":
        p.setdefault("code", p.pop("ts_code", ""))
    else:
        p.setdefault("industry", p.pop("name", ""))
    return fn(**p)


def run_action(cap: str, action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按 `capability.action` 派活；取数抛异常也不打断编排——该票的 key 全进 missing。"""
    name = f"{cap}.{action}"
    if (cap, action) not in HANDLERS:
        return {"metrics": {}, "missing": [], "source": name,
                "asof": None, "window": "", "note": "没有这个动作的取数实现"}
    try:
        return _dispatch(cap, action, params or {})
    except Exception as e:                                     # noqa: BLE001
        return {"metrics": {}, "missing": list(KEYS.get(name, [])), "source": name,
                "asof": None, "window": "", "note": f"{type(e).__name__}: {e}"}


def evidence(cause: Dict[str, Any], fetched: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """按一条原因**自己要的 key** 裁取数结果，再喂 `adjudicate.judge`。

    为什么必须裁：`judge` 见 `missing` 非空就判 UNJUDGEABLE，所以一条原因只该
    关心自己 expect/refute 用到的键——别的键缺了不该拖累它。
    """
    keys = [c.get("key") for c in (cause.get("expect") or []) + (cause.get("refute") or [])
            if isinstance(c, dict) and c.get("key")]
    fetched = fetched or {}
    have = fetched.get("metrics") or {}
    metrics = {k: have[k] for k in keys if k in have and have[k] is not None}
    missing = [k for k in keys if k not in metrics]
    for m in fetched.get("missing") or []:
        if m in keys and m not in missing:
            missing.append(m)
    ev: Dict[str, Any] = {"metrics": metrics, "missing": sorted(set(missing))}
    for k in ("source", "asof", "window", "note"):
        if fetched.get(k):
            ev[k] = fetched[k]
    return ev


def register(runtime: Any) -> None:
    """把九个动作挂到 `equity` / `industry` 两个能力上（handler 签名 `(p, c)`）。"""
    for (cap, action) in HANDLERS:
        runtime.add_handler(cap, action,
                            lambda p, c, cp=cap, ac=action: run_action(cp, ac, p or {}))