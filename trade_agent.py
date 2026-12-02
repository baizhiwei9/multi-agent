#!/usr/bin/env python3
"""Trade Agent（元 Agent）：自己先调事件官，再开多空辩论。

它解决的是上一轮暴露的问题：辩论 Agent 只吃“人工喂的 evidence.calendar”。
本脚本把顺序反过来——

    1. events__scan   事件侦察官：爬虫按关键词搜「这一天」的新闻 → 事件包 + 未来日历
    2. 行情           注入优先（--market-cmd / --market-json）；没注入才自己抓：
                      东财（带重试）→ 新浪（兜底）；单个指数失败只记 missing，不中断
    3. views_then_debate  默认 4 位分析师（配置）逐个出观点 → Supervisor 汇总
                      → Supervisor × 质询方 N 轮；--with-debaters 再加 4 位辩手
    4. report__build  出 Markdown 报告
    5. 落盘           event_scan.json / trade_result.json / trade_report.md

用法（先起 panel：`bash examples/detective_panel/start_panel.sh`）：

    python trade_agent.py --date 2026-11-27 \
        --keywords "国常会,资本市场,A股,MSCI,PMI,韩国央行,工业企业利润" \
        --topic "国常会后 A 股是否开始构筑底部" --rounds 5

行情自己算好时（推荐，与“行情自己算”的口径一致）：

    python trade_agent.py --date 2026-11-27 --market-cmd "python my_market.py"
    python trade_agent.py --date 2026-11-27 --market-json /tmp/market.json

命令/文件的契约（缺字段就当缺，不补 0）：

    {"as_of": "2026-11-27",
     "spot":   {"上证指数": {"close": 3606.49, "chg_pct": 3.73, "amount_yi": null}},
     "history": {"上证指数": {"ma40": 3500.0, "dev_ma40_pct": 3.0, "above_ma40": true,
                             "ret5": 1.2, "ret20": 1.9, "low20": 3400.0}}}

事件官是**自动调用**的：不需要调用方手工拼 calendar，也不允许它跳过。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from multi_agent.observability.flow import FlowTrace
from multi_agent.observability.cost import UsageLedger
from multi_agent.integrations import llm as llm_layer
from examples.detective_panel.panel_config import flow_mode, triage_cfg

HERE = Path(__file__).resolve().parent
PY = sys.executable
DEFAULT_HUB = "http://127.0.0.1:8787"
DEFAULT_TOKEN = "dsktok"


# ───────────────────────────────────────────── 0. 行情（注入优先，抓取兜底）
#: 指数表：(展示名, 东财 secid, 新浪 symbol)
_NAMES = [("上证指数", "1.000001", "sh000001"),
          ("深证成指", "0.399001", "sz399001"),
          ("创业板指", "0.399006", "sz399006"),
          ("科创50", "1.000688", "sh000688")]

_UA = {"User-Agent": "Mozilla/5.0"}


def _read_json_url(url: str, timeout: float = 30) -> Any:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _eastmoney_series(secid: str) -> List[tuple]:
    """东财日线 → [(date, close, amount)]。"""
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=" + secid +
           "&fields1=f1,f2,f3,f4,f5&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
           "&klt=101&fqt=1&beg=20250101&end=20500101")
    data = _read_json_url(url)
    rows = [r.split(",") for r in ((data.get("data") or {}).get("klines") or [])]
    return [(r[0], float(r[2]), float(r[6])) for r in rows if len(r) >= 8]


def _sina_series(symbol: str, n: int = 130) -> List[tuple]:
    """新浪日线 → [(date, close, None)]；东财断连时的兜底源。"""
    url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_s=/CN_MarketDataService."
           f"getKLineData?symbol={symbol}&scale=240&ma=no&datalen={n}")
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", "replace")
    m = re.search(r"=\((.*?)\);?\s*$", raw, re.S)
    rows = json.loads(m.group(1)) if m else []
    return [(r["day"], float(r["close"]), None) for r in rows]


def _series(name: str, secid: str, sina_sym: str,
            retries: int = 2) -> "tuple[Optional[List[tuple]], str]":
    """先东财（重试），失败换新浪；都失败返回 (None, 原因)，不抛异常。"""
    reason = ""
    for _ in range(max(1, retries)):
        try:
            rows = _eastmoney_series(secid)
            if rows:
                return rows, "eastmoney"
            reason = "东财返回空"
        except Exception as e:  # noqa: BLE001 - 单源失败不该中断整局
            reason = f"东财 {type(e).__name__}"
        time.sleep(1)
    try:
        rows = _sina_series(sina_sym)
        if rows:
            return rows, "sina"
        reason = f"{reason} / 新浪返回空"
    except Exception as e:  # noqa: BLE001
        reason = f"{reason} / 新浪 {type(e).__name__}"
    return None, reason


def _snapshot_from(series_by_name: Dict[str, List[tuple]]) -> Dict[str, Any]:
    spot: Dict[str, Any] = {}
    hist: Dict[str, Any] = {}
    as_of = ""
    for name, rows in series_by_name.items():
        closes = [r[1] for r in rows]
        if len(closes) < 2:
            continue
        last_date, close, amount = rows[-1]
        prev = closes[-2]
        as_of = max(as_of, str(last_date))
        ma40 = sum(closes[-40:]) / 40 if len(closes) >= 40 else sum(closes) / len(closes)
        spot[name] = {"close": round(close, 2),
                      "chg_pct": round((close / prev - 1) * 100, 2) if prev else None,
                      "amount_yi": round(amount / 1e8, 2) if amount is not None else None}
        hist[name] = {"ma40": round(ma40, 2),
                      "dev_ma40_pct": round((close / ma40 - 1) * 100, 2) if ma40 else None,
                      "above_ma40": bool(ma40 and close > ma40),
                      "ret5": round((close / closes[-6] - 1) * 100, 2) if len(closes) > 6 else None,
                      "ret20": round((close / closes[-21] - 1) * 100, 2) if len(closes) > 21 else None,
                      "low20": round(min(closes[-20:]), 2)}
    return {"as_of": as_of, "spot": spot, "history": hist}


def market_snapshot(retries: int = 2) -> Dict[str, Any]:
    """四个指数：能取几个取几个；取不到的写进 `missing`，不抛异常。

    以前这里任一指数失败就整局崩（第②步），事件、辩论、报告全不产出。
    """
    got: Dict[str, List[tuple]] = {}
    missing: Dict[str, str] = {}
    sources: Dict[str, str] = {}
    for name, secid, sina_sym in _NAMES:
        rows, source = _series(name, secid, sina_sym, retries=retries)
        if not rows:
            missing[name] = source
            continue
        got[name] = rows
        sources[name] = source
    out = _snapshot_from(got)
    out["missing"] = missing
    out["sources"] = sources
    out["source"] = "snapshot"
    return out


def _run_json_cmd(cmd: str) -> Dict[str, Any]:
    """跑一条命令，读 stdout 的 JSON（契约见文件头）。"""
    proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-500:]
        raise RuntimeError(f"行情命令失败（rc={proc.returncode}）：{tail}")
    text = (proc.stdout or "").strip()
    if not text:
        raise RuntimeError("行情命令没有输出 JSON")
    try:
        return json.loads(text)
    except ValueError as e:
        raise RuntimeError(f"行情命令 stdout 不是 JSON：{e}")


def load_market(market_cmd: str = "", market_json: str = "") -> Dict[str, Any]:
    """行情来源：命令 > JSON 文件 > 自己抓。注入的来源只校验形状，不补数。"""
    if market_cmd:
        data, source = _run_json_cmd(market_cmd), "cmd"
    elif market_json:
        data, source = json.loads(Path(market_json).read_text(encoding="utf-8")), "json"
    else:
        return market_snapshot()
    if not isinstance(data, dict) or not isinstance(data.get("spot"), dict):
        raise RuntimeError("行情缺少 spot（契约：{as_of, spot{name:{close,chg_pct,amount_yi}}}）")
    out = dict(data)
    out.setdefault("history", {})
    out.setdefault("missing", {})
    out["source"] = source
    return out


# ───────────────────────────────────────────── 1. MCP stdio 客户端
class MCP:
    def __init__(self, hub: str = DEFAULT_HUB, token: str = DEFAULT_TOKEN) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(HERE)
        self.p = subprocess.Popen(
            [PY, "-u", "-m", "multi_agent.cli", "mcp-server",
             "--hub", hub, "--token", token, "--name", "trade-agent"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, cwd=str(HERE), env=env)
        self.q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()
        self.seq = 0

    def _pump(self) -> None:
        for line in self.p.stdout:
            line = line.strip()
            if line.startswith("{"):
                try:
                    self.q.put(json.loads(line))
                except ValueError:
                    pass

    def _pump_err(self) -> None:
        for line in self.p.stderr:
            sys.stderr.write("[mcp] " + line)

    def request(self, method: str, params: Dict[str, Any], timeout: float) -> Any:
        self.seq += 1
        mid = self.seq
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                       "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            try:
                msg = self.q.get(timeout=max(1, end - time.time()))
            except queue.Empty:
                break
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["result"]
        raise TimeoutError(f"{method} 超时 {timeout}s")

    def tool(self, name: str, args: Dict[str, Any], timeout: float = 600) -> Dict[str, Any]:
        res = self.request("tools/call", {"name": name, "arguments": args}, timeout)
        task = json.loads(res["content"][0]["text"])
        if task.get("state") != "succeeded":
            raise RuntimeError(f"{name} 失败：{task.get('error') or task.get('state')}")
        return task.get("result") or {}

    def close(self) -> None:
        try:
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


# ───────────────────────────────────────────── 2. 主流程
#: 默认只开**分析师**：人从配置来（config/detective_panel.json 的 analysts 几条就是几个人）
def _analyst_seats() -> List[Dict[str, Any]]:
    from examples.detective_panel.panel_config import analyst_specs
    return [{"capability": spec["id"], "action": "brief", "role": "analyst",
             "name": f"分析师·{spec['name']}"} for spec in analyst_specs()]


ANALYST_SEATS = _analyst_seats()

#: 想回到“正反对辩”时再加：--with-debaters（默认不带）
DEBATER_SEATS = [
    {"capability": "bull_policy", "action": "argue", "role": "bull",
     "name": "正方·政策与基本面"},
    {"capability": "bull_flow", "action": "argue", "role": "bull",
     "name": "正方·资金与技术"},
    {"capability": "bear_valuation", "action": "argue", "role": "bear",
     "name": "反方·估值与盈利"},
    {"capability": "bear_memory", "action": "argue", "role": "bear",
     "name": "反方·历史与情绪反证"},
]

#: 本 panel 实际派活的席位（run() 里会按 --with-debaters 重算）
PARTICIPANTS = ANALYST_SEATS

#: 席位档位：谁用快模型、谁用深模型
MODELS = {
    "analyst_electronics": "detective_fast",
    "analyst_pharma": "detective_fast",
    "bull_policy": "detective_fast",
    "bull_flow": "detective_fast",
    "bear_valuation": "detective_deep",
    "bear_memory": "detective_deep",
}

#: panel 配置（几场 debate、几轮、哪些席位）默认放在这里；PANEL_CONFIG 可覆盖
DEFAULT_CONFIG = HERE / "config" / "detective_panel.json"


def load_panel_config(path: Optional[str] = None) -> Dict[str, Any]:
    """读 panel 配置（与 panel 侧共用一份实现）；文件不在就用空配置。"""
    from examples.detective_panel.panel_config import load_config
    return load_config(path)


def _seat_short(name: str) -> str:
    return str(name).split("·")[-1] if "·" in str(name) else str(name)


def seats_for(cfg: Dict[str, Any], with_debaters: bool = False,
              wanted: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """本次上场的分析师：wanted（--analysts）> 配置 active > 全部；再加可选辩手。"""
    from examples.detective_panel.panel_config import active_specs
    specs = active_specs(cfg, wanted)
    seats = [{"capability": sp["id"], "action": "brief", "role": "analyst",
              "name": f"分析师·{sp['name']}"} for sp in specs]
    if with_debaters:
        have = {c["capability"] for c in seats}
        seats += [c for c in DEBATER_SEATS if c["capability"] not in have]
    return seats


def plan_debates(cfg: Dict[str, Any], seats: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """配置 → 场次清单。改 `debates`/`sessions` 就能改几场，不用动代码。

    - `per_seat`（默认）：每位分析师一场，Debate·电子 / Debate·医药
    - 整数 N：分 N 场，席位按顺序轮流分组（N=1 就是全部席位一场）
    - `sessions`：显式清单 `[{"name": "...", "seats": ["capability", ...]}]`
    """
    pool = {c["capability"]: c for c in seats}
    raw = cfg.get("sessions") or []
    if raw:
        out = []
        for i, item in enumerate(raw):
            caps = [str(c) for c in (item.get("seats") or pool)]
            members = [pool[c] for c in caps if c in pool]
            if members:
                out.append({"name": str(item.get("name") or f"Debate#{i + 1}"),
                            "seats": members})
        if out:
            return out
    mode = cfg.get("debates", "per_seat")
    if isinstance(mode, str) and mode.strip().lower() == "per_seat":
        return [{"name": f"Debate·{_seat_short(c['name'])}", "seats": [c]} for c in seats]
    try:
        n = max(1, int(mode))
    except (TypeError, ValueError):
        n = 1
    n = min(n, len(seats))
    groups: List[List[Dict[str, Any]]] = [[] for _ in range(n)]
    for i, c in enumerate(seats):
        groups[i % n].append(c)
    return [{"name": f"Debate#{i + 1}", "seats": g}
            for i, g in enumerate(groups) if g]


def _news_batches(events: List[Dict[str, Any]], minutes: int = 5) -> List[List[Dict[str, Any]]]:
    """按发布时间的 minutes 窗口分桶（默认 5 分钟一批），空桶自然不出。"""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for e in events:
        ts = str(e.get("published") or e.get("published_at")
                 or e.get("publish_time") or e.get("datetime")
                 or e.get("time") or "").strip()
        key = "未标时间"
        if ts:
            try:
                dt = datetime.strptime(ts.replace("T", " ")[:19], "%Y-%m-%d %H:%M:%S")
                floor_min = (dt.minute // minutes) * minutes
                key = f"{dt.strftime('%Y-%m-%d %H')}:{floor_min:02d}"
            except ValueError:
                key = ts[:16]
        buckets.setdefault(key, []).append(e)
    out = [buckets[k] for k in sorted(buckets) if k != "未标时间"]
    if "未标时间" in buckets:
        out.append(buckets["未标时间"])
    # 批数上限：太碎就并批（每批仍是一个时间窗的连续新闻），避免一次跑几十个模型调用
    cap = 8
    if len(out) > cap:
        head, tail = out[: cap - 1], out[cap - 1:]
        merged = [it for chunk in tail for it in chunk]
        out = head + [merged]
    return out


def _views_then_debate(m, args, seats: List[Dict[str, Any]],
                       evidence: Dict[str, Any], rounds: int,
                       routed: Optional[Dict[str, List[Dict[str, Any]]]] = None,
                       unmatched: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """研究员各出观点 → 经理汇总 → 经理与 Debate 质询方多轮 → 经理终裁。"""
    views: List[Dict[str, Any]] = []
    usage_total: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0,
                                   "cached_tokens": 0}
    #: 按模型记账：流程图底部要显示「每个模型各烧了多少 token / 折合多少钱」。
    ledger = UsageLedger()

    def _use(res: Any, caller: str = "", profile: str = "") -> None:
        """累加各层的 usage，并按模型分桶记账。

        回包有三种形态，按优先级取：`usage_by_model`（debate/run 已按模型拆好）>
        `usage.model` > 回包顶层 `model` > 按 profile 反查。聚合回包若整包记到一档，
        经理（Flash）那半边会被按质询方（Pro）单价记，花费直接差一个数量级。
        """
        payload = res if isinstance(res, dict) else {}
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else None
        by_model = payload.get("usage_by_model")
        by_model = by_model if isinstance(by_model, dict) else None
        if usage is None and not by_model:
            return
        if usage is not None:
            for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                try:
                    usage_total[key] += int(usage.get(key) or 0)
                except (TypeError, ValueError):
                    continue
        if by_model:
            for name, row in by_model.items():
                if isinstance(row, dict):
                    ledger.add(caller, row, model=str(name or ""))
            return
        model = str((usage or {}).get("model") or payload.get("model") or "")
        if not model and profile:
            try:
                model = str(llm_layer.profile_config(profile).get("model") or "")
            except Exception:  # noqa: BLE001 - 反查失败就记未知模型，不阻断
                model = ""
        ledger.add(caller, usage or {}, model=model)
    for i, seat in enumerate(seats, 1):
        print(f"④.a 研究员观点[{i}/{len(seats)}]：{seat['name']}…", flush=True)
        v = m.tool(f"{seat['capability']}__{seat['action']}",
                   {"topic": args.topic, "evidence": evidence, "round": 1,
                    "assigned_events": (routed or {}).get(seat["capability"], [])},
                   timeout=300)
        _use(v, f"研究员·{seat['name']}", "detective_deep")
        text = str(v.get("text") or "")
        views.append({"speaker": seat["name"], "round": 1, "text": text,
                      "stance": v.get("stance"), "capability": seat["capability"]})
        print(f"   {seat['name']}：{text.splitlines()[0][:60] if text else '（空）'}", flush=True)

    print("④.b 经理汇总研究员观点…", flush=True)
    summary = m.tool("supervisor__verdict", {
        "topic": args.topic, "round": 0,
        "participants": [s["name"] for s in seats],
        "transcript": _summary_text(views), "evidence": evidence}, timeout=300)
    _use(summary, "经理汇总", "judge_pro")
    head = str(summary.get("text") or "").splitlines()
    print(f"   经理立场：{head[0][:60] if head else '（空）'}", flush=True)

    print(f"④.c Debate：经理 × 质询方，{rounds} 轮…", flush=True)
    debate = m.tool("debate__run", {
        "topic": args.topic, "max_rounds": rounds, "min_rounds": rounds,
        "participants": [{"capability": "supervisor", "action": "argue",
                          "name": "经理（Supervisor）"},
                         {"capability": "challenger", "action": "argue",
                          "name": "Debate·质询方"}],
        "judge": None, "judge_every_round": False, "stop_on_consensus": False,
        "context": {"evidence": evidence, "prior": str(summary.get("text") or "")},
        "timeout_s": 600, "_timeout_s": 2400}, timeout=2500)
    _use(debate, "辩论", "debate")
    if isinstance(debate, dict) and debate.get("ok") is False:
        raise RuntimeError(f"debate/run 失败：{debate.get('error') or '未知错误'}")
    dt = debate.get("transcript") or []
    print(f"   辩论：轮次 {debate.get('rounds')} / 发言 {len(dt)}", flush=True)

    debate_t = [{"speaker": f"辩论·{t.get('speaker') or '-'}", "round": t.get("round"),
                 "text": str(t.get("text") or ""), "stance": t.get("stance")} for t in dt]

    audit: Dict[str, Any] = {}
    print("④.c2 审计/风控复核…", flush=True)
    audit = m.tool("audit__review", {"topic": args.topic, "evidence": evidence,
                                     "transcript": _summary_text(views + debate_t),
                                     "profile": "judge_pro"}, timeout=300)
    _use(audit, "审计/风控", "judge_pro")
    head_a = str(audit.get("text") or "").splitlines()
    print(f"   审计：{head_a[0][:60] if head_a else '（空）'}", flush=True)

    print("④.d 经理终裁…", flush=True)
    final = m.tool("supervisor__verdict", {
        "topic": args.topic, "round": 0,
        "participants": [s["name"] for s in seats],
        "transcript": _summary_text(views + debate_t), "evidence": evidence}, timeout=300)
    _use(final, "经理终裁", "judge_pro")

    return {
        "mode": "panel", "flow_mode": "views_then_debate", "rounds": rounds,
        "participants": [s["name"] for s in seats],
        "transcript": views + debate_t, "views": views,
        "debate": {"rounds": debate.get("rounds"), "speeches": len(debate_t),
                   "transcript": debate_t, "decision": debate.get("decision")},
        "manager_summary": summary, "audit": audit, "usage": usage_total,
        "cost": ledger.summary(),
        "routing": {"matched": {k: len(v) for k, v in (routed or {}).items() if v},
                    "unmatched": [str(it.get("title") or "") for it in (unmatched or [])]},
        "decision": final.get("decision") or "MODIFY", "judge": final,
        "speeches": len(views) + len(debate_t),
        "stopped_reason": "views_then_debate",
        "chars_used": sum(int(v.get("chars") or 0) for v in [summary, final]),
    }


def _summary_text(transcript: List[Dict[str, Any]], limit: int = 5000) -> str:
    """多场发言压成给经理看的一份汇总稿：每场、每轮、每席都留一行。"""
    if not transcript:
        return ""
    per = max(120, limit // max(1, len(transcript)))
    lines = [f"[{t.get('debate') or '-'}｜R{t.get('round')} {t.get('speaker') or '-'}] "
             f"{str(t.get('text') or '').strip()[:per]}" for t in transcript]
    return "\n".join(lines)[-limit:]


#: 行业分析师的代理标的：从配置的 analysts[].etf 来（新浪日线，失败记 missing）
def _sector_etfs() -> List[tuple]:
    from examples.detective_panel.panel_config import sector_etfs
    return sector_etfs()


_SECTOR_ETFS = _sector_etfs()


def sector_snapshot(etfs: Optional[List[tuple]] = None) -> Dict[str, Any]:
    """行业快照：给本次上场的研究员用；抓不到只记 missing，不中断整局。"""
    items: Dict[str, Any] = {}
    missing: Dict[str, str] = {}
    for name, sym in (etfs if etfs is not None else _SECTOR_ETFS):
        try:
            rows = _sina_series(sym)
        except Exception as e:  # noqa: BLE001
            missing[name] = f"{type(e).__name__}: {e}"
            continue
        closes = [r[1] for r in rows]
        if len(closes) < 25:
            missing[name] = "样本不足（<25 根日线）"
            continue
        close, prev = closes[-1], closes[-2]
        ma20 = sum(closes[-20:]) / 20
        ma40 = (sum(closes[-40:]) / 40 if len(closes) >= 40
                else sum(closes) / len(closes))
        items[name] = {"code": sym, "close": round(close, 3),
                       "chg_pct": round((close / prev - 1) * 100, 2),
                       "ret20": round((close / closes[-21] - 1) * 100, 2),
                       "dev_ma20_pct": round((close / ma20 - 1) * 100, 2),
                       "dev_ma40_pct": round((close / ma40 - 1) * 100, 2),
                       "above_ma20": close > ma20, "above_ma40": close > ma40}
    return {"items": items, "missing": missing, "source": "sina-daily(ETF)"}


def _brief_text(scan: Dict[str, Any], market: Dict[str, Any]) -> str:
    """给 Supervisor 的送审件：事件 + 日历 + 行情，按 audit 限额截断。"""
    lines = ["## 当日事件（爬虫）", scan.get("digest") or "（无）", "", "## 行情"]
    spot = (market or {}).get("spot") or {}
    if not spot:
        lines.append("- （无行情：本次只用事件与日历）")
    for name, v in spot.items():
        chg = v.get("chg_pct")
        chg_txt = f"{chg:+.2f}%" if isinstance(chg, (int, float)) else "—"
        lines.append(f"- {name}: close={v.get('close')}，"
                     f"chg={chg_txt}，成交={v.get('amount_yi')}亿")
    lines.append("")
    lines.append("## 行业（分析师用）")
    sec = (market or {}).get("sectors") or {}
    if not (sec.get("items") or {}):
        lines.append("- （无行业快照：分析师只按事件与日历判断）")
    for name, v in (sec.get("items") or {}).items():
        lines.append(f"- {name}（{v.get('code')}）：收 {v.get('close')}，"
                     f"当日 {v.get('chg_pct')}%，20 日 {v.get('ret20')}%，"
                     f"距 MA20 {v.get('dev_ma20_pct')}%")
    lines.append("")
    lines.append("## 未来日历")
    for c in scan.get("calendar") or []:
        note = str(c.get("note") or "").strip()
        lines.append(f"- {c.get('date')} {c.get('event')}"
                     + (f"（{note[:120]}）" if note else ""))
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    m = MCP(args.hub, args.token)
    try:
        m.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                 "clientInfo": {"name": "trade-agent", "version": "1"}}, 30)
        tools = [t["name"] for t in m.request("tools/list", {}, 30)["tools"]]
        print("MCP 工具:", tools, flush=True)
        if "events__scan" not in tools:
            raise RuntimeError("panel 没有注册 events__scan；先重启 panel")

        # 1) 事件官：爬虫搜当天 + 事件官补未来日历
        print(f"① events__scan：{args.date} / {args.keywords}", flush=True)
        scan = m.tool("events__scan", {
            "date": args.date, "keywords": args.keywords,
            "horizon_days": args.horizon, "pages": args.pages,
            "llm": args.llm,
            "_timeout_s": 900,
        }, timeout=700)
        print(f"   当日事件 {len(scan.get('events') or [])} 条；"
              f"未来日历 {len(scan.get('scheduled') or [])} 条", flush=True)
        for e in (scan.get("scheduled") or []):
            print(f"   - {e['date']} {e['event']}", flush=True)

        # 1.5) 新闻评估：新闻太多，先按 batch_minutes（默认 5 分钟）分窗口，再让新闻研究员打分
        triage: Dict[str, Any] = {}
        tcfg = triage_cfg(load_panel_config(args.config))
        if scan.get("events") and "news__triage" in tools and tcfg["enabled"]:
            batches = _news_batches(scan["events"], tcfg["batch_minutes"])
            kept_all: List[Dict[str, Any]] = []
            scanned = 0
            degraded = False
            print(f"①.5 news__triage：{len(scan['events'])} 条 → {len(batches)} 批"
                  f"（{tcfg['batch_minutes']} 分钟/批；空批跳过）…", flush=True)
            for chunk in batches:
                r = m.tool("news__triage", {"topic": args.topic, "items": chunk,
                                            "limit": tcfg["limit"],
                                            "min_score": tcfg["min_score"],
                                            "profile": tcfg["profile"]}, timeout=300)
                scanned += int(r.get("scanned") or len(chunk))
                kept_all += r.get("kept") or []
                degraded = degraded or bool(r.get("degraded"))
            kept_all.sort(key=lambda it: -(it.get("importance") or 0))
            kept_all = kept_all[: tcfg["limit"]]
            triage = {"scanned": scanned, "kept": kept_all,
                      "dropped": max(0, scanned - len(kept_all)),
                      "min_score": tcfg["min_score"], "limit": tcfg["limit"],
                      "batch_minutes": tcfg["batch_minutes"], "batches": len(batches),
                      "degraded": degraded,
                      "reason": "部分批次模型不可用，按上游分值兜底" if degraded else ""}
            scan["triage"] = triage
            print(f"   新闻评估：{scanned} 条 → 重要 {len(kept_all)} 条 / 丢 {triage['dropped']}"
                  f"（{len(batches)} 批；degraded={degraded}）", flush=True)
            if kept_all:
                scan["digest_curated"] = ("## 精选新闻（新闻评估后，按重要性）\n"
                                          + "\n".join(
                    f"- [{it.get('importance')}/10 {it.get('impact')}] "
                    f"{it.get('title')}｜{it.get('why')}" for it in kept_all))
        elif scan.get("events") and not tcfg["enabled"]:
            print("   新闻评估：配置已关（triage.enabled=false），跳过", flush=True)
        elif scan.get("events"):
            print("   新闻评估跳过：panel 没注册 news__triage", flush=True)

        # 1.6) Coordinator 分发：按每位研究员自己的关键词把事件派下去（一条可命中多人）
        from examples.detective_panel.panel_config import active_specs, route_events
        _cfg = load_panel_config(args.config)
        _specs = active_specs(_cfg, args.analysts)
        routed, unmatched = route_events(
            (triage.get("kept") or scan.get("events") or []), _specs)
        hit_n = sum(len(v) for v in routed.values())
        print(f"①.6 Coordinator 分发：命中 {hit_n} 条次 → "
              f"{ {k: len(v) for k, v in routed.items() if v} }；"
              f"未命中 {len(unmatched)} 条 → 直接给经理", flush=True)

        # 2) 行情：注入优先；抓取失败只降级，不中断
        print(f"② 行情（{args.market_cmd or args.market_json or '自动抓取'}）…", flush=True)
        try:
            market = load_market(args.market_cmd, args.market_json)
        except Exception as e:  # noqa: BLE001 - 行情缺了也要出事件与辩论
            print(f"   行情不可用：{type(e).__name__}: {e}", flush=True)
            market = {"as_of": "", "spot": {}, "history": {},
                      "missing": {"全部": str(e)}, "source": "unavailable"}
        spot = market.get("spot") or {}
        if spot:
            spot_txt = ", ".join(
                f"{k} {v.get('close')}({(v.get('chg_pct') or 0):+.2f}%)"
                for k, v in spot.items())
            print(f"   as_of {market.get('as_of')}：{spot_txt}", flush=True)
        else:
            print("   行情为空：后续辩论只用事件与日历（不补 0、不编数）", flush=True)
        for name, why in (market.get("missing") or {}).items():
            print(f"   缺 {name}：{why}", flush=True)
        if market.get("sources"):
            print(f"   源：{market['sources']}", flush=True)

        # 2a) panel 配置先读：研究员名单/场次/轮数都要用，行业快照也按“本次上场的人”取
        cfg = load_panel_config(args.config)

        # 2b) 行业快照（给本次上场的研究员）；注入的 market.sectors 优先
        sectors = market.get("sectors") if isinstance(market.get("sectors"), dict) else None
        if not sectors:
            try:
                from examples.detective_panel.panel_config import active_specs, sector_etfs
                sectors = sector_snapshot(sector_etfs(specs=active_specs(cfg, args.analysts)))
            except Exception as e:  # noqa: BLE001
                sectors = {"items": {}, "missing": {"行业": f"{type(e).__name__}: {e}"}}
        if sectors.get("items"):
            txt = "、".join(
                f"{k} {v.get('chg_pct'):+.2f}%（20日 {v.get('ret20'):+.1f}%）"
                for k, v in sectors["items"].items())
            print(f"   行业：{txt}", flush=True)
        for k, why in (sectors.get("missing") or {}).items():
            print(f"   缺行业 {k}：{why}", flush=True)

        # 3) 监理：把事件 + 行情压成送审件（零 token，超长截断）
        brief = ""
        sup: Dict[str, Any] = {}
        if "handoff__pack" in tools:
            print("③ handoff__pack：事件 + 行情 → 送审件…", flush=True)
            sup = m.tool("handoff__pack", {
                "payload": _brief_text(scan, market),
                "kind": "evidence_brief", "target": "debate",
                "project": "detective_panel", "_timeout_s": 120,
            }, timeout=180)
            brief = sup.get("payload") or ""
            print(f"   送审件 {len(brief)} 字；截断={sup.get('truncated')}；"
                  f"提示={sup.get('notes')}", flush=True)
        else:
            print("③ panel 未注册 handoff__pack，跳过送审", flush=True)

        # 4) 辩论：事件日历 + 送审件自动注入 evidence
        evidence = {
            "as_of": args.date,
            "market": market,
            "sectors": sectors,
            "events_digest": scan.get("digest_curated") or scan.get("digest") or "",
            "supervisor_brief": brief,
            "calendar": scan.get("calendar") or [],
        }
        # 4) 辩论：几场 debate 由配置决定（config/detective_panel.json），不改代码
        seats = seats_for(cfg, args.with_debaters, args.analysts)
        rounds = int(args.rounds or cfg.get("rounds") or 3)
        mode = flow_mode(cfg)
        if mode == "views_then_debate":
            # 研究员各出观点 → 经理汇总 → 经理与 Debate 质询方多轮 → 经理终裁
            result = _views_then_debate(m, args, seats, evidence, rounds,
                                        routed=routed, unmatched=unmatched)
        else:
            sessions = plan_debates(cfg, seats)
            judge_cfg = ({"capability": "supervisor", "action": "verdict",
                          "name": "Supervisor（经理/终审）"}
                         if cfg.get("judge_every_round") else None)
            panels: List[Dict[str, Any]] = []
            for i, sess in enumerate(sessions, 1):
                params = {
                    "topic": f"{args.topic}｜{sess['name']}",
                    "max_rounds": rounds,
                    "min_rounds": rounds,
                    "participants": sess["seats"],
                    "judge": judge_cfg,
                    "judge_every_round": bool(judge_cfg),
                    "judge_stop_on_converge": False,
                    "stop_on_consensus": False,
                    "max_tokens": 400000,
                    "timeout_s": 600,
                    "_timeout_s": 2400,
                    "context": {"evidence": evidence, "models": MODELS},
                }
                print(f"④ debate__run[{i}/{len(sessions)}]：{sess['name']}｜{rounds} 轮 × "
                      f"{len(sess['seats'])} 席（calendar {len(evidence['calendar'])} 条）…",
                      flush=True)
                r = m.tool("debate__run", params, timeout=2500)
                print(f"   {sess['name']}：轮次 {r.get('rounds')} / 发言 "
                      f"{len(r.get('transcript') or [])} / 决策 {r.get('decision')}", flush=True)
                panels.append({**sess, "result": r})

            transcript: List[Dict[str, Any]] = []
            for p in panels:
                for t in p["result"].get("transcript") or []:
                    transcript.append({**t, "debate": p["name"]})
            speakers = [c["name"] for p in panels for c in p["seats"]]

            # 4.5) 讨论完 → 向经理（Supervisor）汇报，由经理汇总，再出报告
            print(f"④.5 supervisor__verdict：汇总 {len(panels)} 场 debate → 经理汇报…",
                  flush=True)
            summary = m.tool("supervisor__verdict", {
                "topic": args.topic, "round": 0, "session": "summary",
                "participants": speakers,
                "transcript": _summary_text(transcript),
                "evidence": evidence}, timeout=300)
            print(f"   经理汇总：{str(summary.get('text') or '').splitlines()[0][:60]}", flush=True)

            result = {
                "mode": "panel", "flow_mode": "analyst_debate", "rounds": rounds,
                "participants": speakers, "transcript": transcript,
                "decision": summary.get("decision") or "MODIFY",
                "judge": summary, "stopped_reason": "multi_debate",
                "speeches": len(transcript),
                "chars_used": sum(int(p["result"].get("chars_used") or 0) for p in panels),
                "debates": [{"name": p["name"], "seats": [c["name"] for c in p["seats"]],
                             "rounds": p["result"].get("rounds"),
                             "speeches": len(p["result"].get("transcript") or []),
                             "decision": p["result"].get("decision"),
                             "judge": str((p["result"].get("judge") or {}).get("text") or "")}
                            for p in panels],
            }
            # 旧口径（analyst_debate）也要出成本表：按每场 debate 的分桶 usage 记账，
            # 否则 trace.cost 为空、图上看起来这局没花钱。
            _ledger_panels = UsageLedger()
            for _p in panels:
                _by_model = _p["result"].get("usage_by_model") or {}
                if isinstance(_by_model, dict) and _by_model:
                    for _name, _row in _by_model.items():
                        if isinstance(_row, dict):
                            _ledger_panels.add("辩论·%s" % _p["name"], _row,
                                               model=str(_name or ""))
                else:
                    _ledger_panels.add("辩论·%s" % _p["name"],
                                       _p["result"].get("usage") or {}, model="未知模型")
            result["usage"] = {
                "prompt_tokens": sum(r["prompt"] for r in _ledger_panels.rows.values()),
                "completion_tokens": sum(r["completion"] for r in _ledger_panels.rows.values()),
                "cached_tokens": sum(r["cached"] for r in _ledger_panels.rows.values()),
            }
            result["cost"] = _ledger_panels.summary()

        # 4.5) 先把消息流整理出来：它要交给 Reporter，报告里有一节，
        #      而不是等报告写完再补一张只落在硬盘上的图
        trace = None
        flow_payload: Dict[str, Any] = {}
        if not args.no_diagram:
            trace = FlowTrace.from_bundle(
                scan, market, result, report_chars=0, topic=args.topic,
                brief_chars=len(brief),
                brief_truncated=bool(sup.get("truncated")))
            # 花费与通道都挂在 trace 上：画图时直接读，报告里也拿同一份口径
            trace.cost = result.get("cost") or {}
            flow_payload = {"rows": trace.as_rows(), "actors": list(trace.actors),
                            "rounds": result.get("rounds"),
                            "speeches": len(result.get("transcript") or []),
                            "cost": trace.cost,
                            "image": "flow.jpg"}
            print(f"   消息流：{len(flow_payload['rows'])} 条；"
                  f"{result.get('rounds')} 轮 × {len(seats)} 席", flush=True)

        # 5) 报告（panel + 消息流一起交给 Reporter）
        print("⑤ report__build…", flush=True)
        rep = m.tool("report__build", {"topic": args.topic, "panel": result,
                                       "evidence": evidence, "triage": triage,
                                       "flow": flow_payload,
                                       "usage": result.get("usage") or {}}, timeout=180)
        md = rep.get("markdown") or ""

        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "event_scan.json").write_text(
            json.dumps(scan, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "trade_result.json").write_text(
            json.dumps({"scan": scan, "market": market,
                        "handoff": sup, "debate": result},
                       ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "trade_report.md").write_text(md, encoding="utf-8")
        print(f"\n报告：{out / 'trade_report.md'}（{len(md)} 字）", flush=True)

        # 落盘消息传递图：角色 + 消息 + 载荷摘要（Reporter 已在报告里引用）
        if trace is not None:
            trace.meta["report_chars"] = len(md)
            trace.save_json(out / "flow_trace.json")
            try:
                trace.render(out / "flow.jpg")
                print(f"消息传递图：{out / 'flow.jpg'}", flush=True)
            except Exception as exc:  # noqa: BLE001 - 画图失败不影响报告
                print(f"消息传递图跳过：{exc}（pip install pillow / 设置 FLOW_FONT）",
                      flush=True)
        judge = (result.get("judge") or {})
        # 日志官：把本次遗憾记成 Markdown（0 token，纯规则；失败只提示，不阻断交付）
        try:
            from multi_agent.integrations.logger import record as _logger_record
            log_info = _logger_record({
                "out_dir": str(out), "project": "detective-panel",
                "run_id": out.name, "report_path": str(out / "trade_report.md"),
                "parts": {"scan": scan, "market": market, "panel": result,
                          "handoff": sup, "report": rep},
            })
            log_path = (log_info.get("files") or {}).get("log")
            if log_path:
                print(f"日志官：{log_path}（Markdown）", flush=True)
        except Exception as exc:  # noqa: BLE001 - 日志失败不能让报告丢
            print(f"日志官跳过：{type(exc).__name__}: {exc}", flush=True)
        print("裁决：", (judge.get("text") or "")[:500].replace("\n", " "), flush=True)
        return 0
    finally:
        m.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Trade Agent：先事件官，再辩论")
    ap.add_argument("--date", required=True, help="事件日 YYYY-MM-DD")
    ap.add_argument("--keywords",
                    default="国常会,资本市场,A股,MSCI,PMI,美联储,韩国央行,统计局,四大行,工业企业利润",
                    help="逗号分隔的事件关键词")
    ap.add_argument("--topic", default="国常会后 A 股是否开始构筑底部")
    ap.add_argument("--analysts", default=None,
                    help="本次用哪些研究员：逗号分隔，写 id 或名字都行"
                         "（如 宏观,AI）；默认用配置里的 active，未配就是全部")
    ap.add_argument("--config", default=None,
                    help="panel 配置（几场 debate / 几轮 / 席位），默认 config/detective_panel.json"
                         "；也可用 PANEL_CONFIG 指定")
    ap.add_argument("--rounds", type=int, default=None,
                    help="覆盖配置里的轮数（默认读 config 的 rounds，未配则 3）")
    ap.add_argument("--horizon", type=int, default=5)
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--llm", default="auto", choices=("auto", "always", "never"),
                    help="大模型兜底：auto=爬虫/规则不足才用")
    ap.add_argument("--hub", default=DEFAULT_HUB)
    ap.add_argument("--token", default=DEFAULT_TOKEN)
    ap.add_argument("--out-dir", default=str(HERE / "trade_out"))
    ap.add_argument("--market-cmd", default="",
                    help="行情取数命令：stdout 回 JSON（契约见文件头），优先于 --market-json")
    ap.add_argument("--market-json", default="",
                    help="行情 JSON 文件路径；不传则自己抓（东财重试 → 新浪兜底）")
    ap.add_argument("--with-debaters", action="store_true",
                    help="再加 4 位正/反辩手（默认只有分析师与 Debate 对话）")
    ap.add_argument("--no-diagram", action="store_true",
                    help="不生成 flow.jpg（默认每次运行都生成）")
    args = ap.parse_args(argv)
    if isinstance(getattr(args, "analysts", None), str):
        args.analysts = [w.strip() for w in args.analysts.replace("，", ",").split(",")
                         if w.strip()]
    args.keywords = ",".join(x for x in args.keywords.split(",") if x.strip())
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
