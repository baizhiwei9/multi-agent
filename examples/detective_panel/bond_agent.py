"""债券交易员链路：取债券 ETF 日线 → 算 MA40/MA160 → 新闻 → 两席观点 → 经理 → 风控 → 报告。

用法（不需要起 panel，进程内跑）：

    python examples/detective_panel/bond_agent.py \
        --date 2026-11-27 --symbol sh511260 \
        --news-cmd "cat news.json" --out-dir bond_out

- 新闻：`--news-cmd` / `NEWS_FETCH_CMD` / `--news-file` / `--news`（复用 news/collect 的取数层）
- 模型：`LLM_URL/LLM_MODEL/LLM_TOKEN`；没配就是“模拟”，报告标“结论不作数”
- 风控是**规则优先**：死叉或 MA160 向下时，经理的多头结论会被降档/否决
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from examples.detective_panel import bond as B            # noqa: E402
from examples.detective_panel import evidence as E       # noqa: E402
from examples.detective_panel import project as P        # noqa: E402
from multi_agent.integrations import llm as llm_layer  # noqa: E402

SIM_TAG = P.SIM_TAG


def _ask(profile: str, system: str, prompt: str) -> Dict[str, Any]:
    return P._ask_llm(profile, system, prompt)


def _label(text: str) -> str:
    for word, tag in (("多", "BULL"), ("空", "BEAR"), ("观望", "NEUTRAL")):
        if f"立场：{word}" in text or f"方向：{word}" in text:
            return tag
    return "NEUTRAL"


def _kb(person: Dict[str, Any], news: List[Dict[str, Any]], topic: str) -> str:
    return P._kb_retrieve(person, {"topic": topic, "assigned_events": news})


def speak_macro(state: Dict[str, Any], news: List[Dict[str, Any]], cfg: Dict[str, Any],
                topic: str, yields: Dict[str, Any] | None = None) -> Dict[str, Any]:
    person = {"capability": "bond_macro", "name": "债券·宏观交易员",
              "kb": (cfg.get("seats") or {}).get("bond_macro", {}).get("kb", "")}
    prompt = B.macro_prompt(state, news, cfg.get("calendar"), yields)
    kb = _kb(person, news, topic)
    if kb:
        prompt = f"{prompt}\n\n{kb}"
    res = _ask("detective_deep", B.BOND_SYSTEM, prompt)
    text = str(res.get("text") or "") or f"{SIM_TAG} 未配模型，宏观席不出结论（{res.get('reason') or '端点未配置'}）"
    return E.attach({"speaker": "债券·宏观交易员", "text": text, "stance": _label(text),
                     "simulated": bool(res.get("degraded")), "reason": res.get("reason") or "",
                     "profile": "detective_deep", "usage": res.get("usage") or {}}, text)


def speak_technical(state: Dict[str, Any], news: List[Dict[str, Any]], cfg: Dict[str, Any],
                    topic: str) -> Dict[str, Any]:
    person = {"capability": "bond_technical", "name": "债券·技术交易员",
              "kb": (cfg.get("seats") or {}).get("bond_technical", {}).get("kb", "")}
    prompt = B.technical_prompt(state, news)
    kb = _kb(person, news, topic)
    if kb:
        prompt = f"{prompt}\n\n{kb}"
    res = _ask("detective_deep", B.BOND_SYSTEM, prompt)
    text = str(res.get("text") or "") or f"{SIM_TAG} 未配模型，技术席不出结论（{res.get('reason') or '端点未配置'}）"
    return E.attach({"speaker": "债券·技术交易员", "text": text, "stance": _label(text),
                     "simulated": bool(res.get("degraded")), "reason": res.get("reason") or "",
                     "profile": "detective_deep", "usage": res.get("usage") or {}}, text)


def manager(state: Dict[str, Any], views: List[Dict[str, Any]], news: List[Dict[str, Any]]) -> Dict[str, Any]:
    prompt = B.manager_prompt(state, views, news)
    res = _ask("judge_pro", B.BOND_SYSTEM, prompt)
    text = str(res.get("text") or "") or f"{SIM_TAG} 未配模型，经理不出结论（{res.get('reason') or '端点未配置'}）"
    return E.attach({"speaker": "经理", "text": text, "stance": _label(text),
                     "simulated": bool(res.get("degraded")), "profile": "judge_pro",
                     "usage": res.get("usage") or {}}, text)


def risk_review(state: Dict[str, Any], gate: Dict[str, Any], manager_text: str,
                cfg: Dict[str, Any]) -> Dict[str, Any]:
    seat = (cfg.get("seats") or {}).get("risk_manager") or {}
    person = {"capability": "risk_manager", "name": "风控（Risk Manager）",
              "kb": seat.get("kb", ""), "skills": seat.get("skills") or []}
    prompt = B.risk_prompt(state, gate, manager_text)
    kb = _kb(person, [], "")
    if kb:
        prompt = f"{prompt}\n\n{kb}"
    res = _ask("judge_pro", B.BOND_SYSTEM, prompt)
    risk_text = str(res.get("text") or "") \
        or f"{SIM_TAG} 模型未参与，规则闸门仍有效：{gate['gate']}（{'；'.join(gate['reasons'])}）"
    return E.attach({"speaker": "风控（Risk Manager）", "text": risk_text,
                     "gate": gate["gate"], "reasons": gate["reasons"],
                     "simulated": bool(res.get("degraded")), "profile": "judge_pro",
                     "usage": res.get("usage") or {}}, risk_text)


def collect_news(cfg: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    searcher = P.NewsSearcher(limit=20)
    params = {"keywords": args.keywords or "、".join(cfg.get("keywords") or []),
              "cmd": args.news_cmd or os.environ.get("NEWS_FETCH_CMD") or "",
              "items": []}
    if args.news_file:
        params["file"] = args.news_file
    if args.news:
        params["text"] = args.news
    return searcher.collect(params)


def triage(items: List[Dict[str, Any]], cfg: Dict[str, Any], topic: str) -> Dict[str, Any]:
    tcfg = cfg.get("triage") or {}
    if not tcfg.get("enabled", True) or not items:
        return {"kept": items, "scanned": len(items), "dropped": 0,
                "min_score": tcfg.get("min_score"), "limit": tcfg.get("limit"),
                "degraded": True, "reason": "triage 关闭或无候选"}
    proj = P.DetectivePanelProject()
    return proj._news_triage({"topic": topic, "items": items,
                              "limit": tcfg.get("limit") or 12,
                              "min_score": tcfg.get("min_score") or 6,
                              "profile": "detective_fast"}, {})


# ───────────────────────────────────────────────── 花费折算
def _pricing() -> Dict[str, Any]:
    """单价表在 config/llm.json 的 pricing.models：每百万 token 的人民币价（闲时口径）。"""
    return (llm_layer.load_config().get("pricing") or {}).get("models") or {}


def cost_summary(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按端点回的真实 usage × 单价表算本局花费。没定价的模型按 0 计并单列出来。"""
    table = _pricing()
    unit = 1_000_000
    rows: List[Dict[str, Any]] = []
    missing: List[str] = []
    total = 0.0
    for call in calls:
        usage = call.get("usage") or {}
        if not usage:
            continue
        model = str(usage.get("model") or "")
        prompt = int(usage.get("prompt_tokens") or usage.get("prompt") or 0)
        cached = int(usage.get("cached_tokens") or usage.get("cached") or 0)
        completion = int(usage.get("completion_tokens") or usage.get("completion") or 0)
        price = table.get(model) if isinstance(table.get(model), dict) else None
        if price is None:
            missing.append(model or str(call.get("profile") or "?"))
            cost = 0.0
        else:
            cost = ((prompt - cached) * float(price.get("input") or 0)
                    + cached * float(price.get("cached_input") or 0)
                    + completion * float(price.get("output") or 0)) / unit
        total += cost
        rows.append({"profile": call.get("profile") or "", "model": model or "—",
                     "prompt": prompt, "cached": cached, "completion": completion,
                     "cost": cost})
    return {"rows": rows, "total": total, "missing": missing}


def _cost_block(cost: Dict[str, Any]) -> List[str]:
    if not cost.get("rows"):
        return ["- 端点没回 usage，本局花费无法核算"]
    out = ["| 档位 | 模型 | 输入 | 缓存命中 | 输出 | 花费 |", "|---|---|---|---|---|---|"]
    for row in cost["rows"]:
        out.append(f"| {row['profile'] or '—'} | {row['model']} | {row['prompt']} | "
                   f"{row['cached']} | {row['completion']} | ¥{row['cost']:.4f} |")
    out.append(f"| **合计** | | | | | **¥{cost['total']:.4f}** |")
    if cost.get("missing"):
        out.append(f"- 未定价模型（按 0 计）：{', '.join(sorted(set(cost['missing'])))}")
    out.append("- 口径：闲时单价；工作日 9-12、14-18 点为高峰，单价翻倍")
    return out


def build_report(topic: str, state: Dict[str, Any], gate: Dict[str, Any],
                 views: List[Dict[str, Any]], mgr: Dict[str, Any],
                 risk: Dict[str, Any], triage_res: Dict[str, Any],
                 simulated: bool, yields: Dict[str, Any] | None = None,
                 cost: Dict[str, Any] | None = None) -> str:
    def line(v: Dict[str, Any]) -> str:
        body = str(v.get("text") or "").replace("\n", " ").strip()
        return f"- **{v.get('speaker')}**（{v.get('stance') or '—'}）：{body[:600]}"

    def _imp(it):
        val = it.get("importance")
        return f"{val}/10" if isinstance(val, (int, float)) else "未评分"

    news_lines = [f"- `{_imp(it)}` {it.get('title')}（{it.get('impact') or '—'}）"
                  for it in (triage_res.get("kept") or [])[:10]] or ["- （本轮没有过线新闻）"]
    if triage_res.get("degraded"):
        news_lines.insert(0, f"- 注意：新闻评估未用模型（{triage_res.get('reason') or 'degraded'}），"
                            "下面是按上游分值兜底的顺序，不是模型打分")
    def _ev_row(name: str, v: Dict[str, Any]) -> str:
        facts = v.get("evidence_facts") or []
        miss = "；".join(v.get("evidence_missing") or [])
        verdict = "达标" if v.get("evidence_ok") else (f"未达标（缺 {miss}）" if miss else "未达标")
        return f"| {name} | {v.get('stance') or '—'} | {len(facts)} 条 | {verdict} |"

    mgr_line = str(mgr.get("text") or "").replace("\n", " ").strip()
    seats = [("债券·宏观交易员", views[0]), ("债券·技术交易员", views[1]),
             ("经理", mgr), ("风控", risk)]
    ev_rows = [_ev_row(n, v) for n, v in seats]
    real = [v for _, v in seats if not v.get("simulated")]
    ok_n = sum(1 for v in real if v.get("evidence_ok"))
    ev_summary = ("；".join([f"达标 {ok_n}/{len(real)} 席"]
                            + [f"{n} {len(v.get('evidence_facts') or [])} 条" for n, v in seats]))

    parts = [
        f"# 债券交易员裁决：{topic}", "",
        f"- 数据：{state.get('symbol')}｜{state['date']}｜收 {state['close']:.3f}",
        f"- 口径：{B.DATA_TAG}；MA{state['fast']}/MA{state['slow']}；风控规则见下",
        f"- 运行：{'含模拟发言（结论不作数）' if simulated else '模型实跑'}", "",
        "## 结论（先看这个）",
        f"- 方向与仓位：{mgr_line[:240] or '（经理未给结论）'}",
        f"- 风控：{gate['gate']}（{'；'.join(gate['reasons'])}）",
        (f"- 技术面：MA{state['fast']} 在 MA{state['slow']} 上方，差值 {state['spread_pct']:+.2f}%；"
         f"MA{state['slow']} {'向上' if state.get('ma_slow_up') else '向下'}；"
         f"160 日区间位置 {state.get('position_pct'):.0f}%"
         if state["ma_fast"] >= state["ma_slow"] else
         f"- 技术面：MA{state['fast']} 低于 MA{state['slow']}；"
         f"MA{state['slow']} {'向上' if state.get('ma_slow_up') else '向下'}；"
         f"160 日区间位置 {state.get('position_pct'):.0f}%"),
        f"- 证据充分性：{ev_summary}", "",
        "## 证据充分性", "| 席位 | 结论 | 可核对事实 | 判定 |", "|---|---|---|---|",
        *ev_rows, "",
        "## 均线状态", B._ma_block(state), "",
        "## 收益率与利差", B._yield_block(yields), "",
        "## 新闻评估",
        (f"- 扫描 {triage_res.get('scanned')} 条 → 重要 {len(triage_res.get('kept') or [])} 条"
         f" / 丢弃 {triage_res.get('dropped')} 条"
         if not triage_res.get("degraded") else
         f"- 扫描 {triage_res.get('scanned')} 条 → 模型未参与，按上游分值保留 "
         f"{len(triage_res.get('kept') or [])} 条"),
        *news_lines, "",
        "## 两席观点", line(views[0]), line(views[1]), "",
        "## 经理结论", line(mgr), "",
        f"## 风控闸门：{gate['gate']}",
        f"- 规则：{'；'.join(gate['reasons'])}",
        f"- 风控意见：{str(risk.get('text') or '').replace(chr(10), ' ')[:600]}", "",
        "## 模型与花费（本局实测）",
        *(_cost_block(cost or {})),
    ]
    return "\n".join(parts)


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="债券交易员：MA40/160 + 新闻 + 风控")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--symbol", default="")
    ap.add_argument("--topic", default="债券最近到顶还是底？美联储加息对债券利多还是利空？")
    ap.add_argument("--keywords", default="")
    ap.add_argument("--news-cmd", default="")
    ap.add_argument("--news-file", default="")
    ap.add_argument("--news", default="")
    ap.add_argument("--out-dir", default=str(HERE / "bond_out"))
    ap.add_argument("--config", default="")
    args = ap.parse_args(argv)

    cfg = B.load_config(args.config or None)
    symbol = args.symbol or cfg.get("default_symbol") or "sh511260"
    rows = B.fetch_closes(symbol)
    state = B.ma_state(rows, **(cfg.get("ma") or {}))
    state["symbol"] = symbol
    gate = B.risk_gate(state, cfg)
    try:
        yields = B.fetch_yields()
    except Exception as exc:  # noqa: BLE001 - 收益率取不到不打断整局
        yields = {"ok": False, "values": {}, "missing": {"all": f"{type(exc).__name__}: {exc}"}}

    news_pack = collect_news(cfg, args)
    items = news_pack.get("events") or []
    tri = triage(items, cfg, args.topic)
    kept = tri.get("kept") or []

    views = [speak_macro(state, kept, cfg, args.topic, yields),
             speak_technical(state, kept, cfg, args.topic)]
    mgr = manager(state, views, kept)
    risk = risk_review(state, gate, str(mgr.get("text") or ""), cfg)
    simulated = any(v.get("simulated") for v in views) or mgr.get("simulated") or risk.get("simulated")

    calls = [{"profile": "detective_fast", "usage": tri.get("usage") or {}},
             {"profile": "detective_deep", "usage": views[0].get("usage") or {}},
             {"profile": "detective_deep", "usage": views[1].get("usage") or {}},
             {"profile": "judge_pro", "usage": mgr.get("usage") or {}},
             {"profile": "judge_pro", "usage": risk.get("usage") or {}}]
    cost = cost_summary(calls)
    md = build_report(args.topic, state, gate, views, mgr, risk, tri, bool(simulated),
                      yields, cost)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "bond_report.md").write_text(md, encoding="utf-8")
    (out / "bond_state.json").write_text(json.dumps(
        {"topic": args.topic, "state": state, "gate": gate, "yields": yields,
         "views": views,
         "manager": mgr, "risk": risk, "triage": tri, "news": items[:20],
         "cost": cost, "simulated": bool(simulated)}, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"标的 {symbol}｜{state['date']} 收 {state['close']:.3f}｜"
          f"MA{state['fast']} {state['ma_fast']:.3f} / MA{state['slow']} {state['ma_slow']:.3f}"
          f"（{state['spread_pct']:+.2f}%）｜MA{state['slow']}{'向上' if state['ma_slow_up'] else '向下'}")
    print(f"新闻：扫描 {tri.get('scanned')} → 重要 {len(kept)}；"
          f"风控闸门：{gate['gate']}（{'；'.join(gate['reasons'])}）")
    vals = yields.get("values") or {}
    if vals:
        print("收益率：" + "；".join(
            f"{k} {v['value']:.4f}%（{v['date']}）" for k, v in vals.items())
            + (f"；中美利差 {yields['spread']['value']:+.2f}pp" if yields.get("spread") else ""))
    else:
        print(f"收益率：未取到（{yields.get('missing')}）")
    print(f"花费：¥{cost['total']:.4f}（{len(cost['rows'])} 次模型调用）")
    print(f"报告：{out / 'bond_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())