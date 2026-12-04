"""一句话入口：贴一句话，跑完一局，报告落到 examples/detective_panel/out/。

    python examples/detective_panel/run_topic.py "国常会后A股是否开始构筑底部"

不用记 --topic / --keywords / --news-cmd：

    · 关键词从句子里自动切（停用词切段 + 段内 3 字前后缀），也可 --keywords 覆盖
    · 取数默认调 fetch_news.py（新浪 7x24 + 央视），窗口 --hours / --pages 可调
    · 行情不抓——你要技术面就自己算好，--evidence 传 market 字段
    · 买卖新闻抓不到的「预定事件」交给事件官：加 --events 就地跑 EventOfficer
      （月末调仓 / 期权到期 / 季末结算，0 token，标 fact 或 inferred）
    · 报告固定写到 out/<日期-时间>-<句子前若干字>.md，路径最后打印

跑完在 out/ 里就是一份 Markdown 报告，直接看、直接发。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
PANEL_DIR = Path(__file__).resolve().parent
OUT_DIR = PANEL_DIR / "out"

#: 纯功能词：整段等于它就没意义（如"是否""开始"）
STOPWORDS: List[str] = [
    "会不会", "有没有", "是不是", "怎么样", "为什么", "什么", "怎么", "如何",
    "是否", "能否", "开始", "已经", "现在", "最近", "今天", "明天", "后面",
    "行情", "影响", "东西", "一个", "这个", "那个", "哪些", "多少", "多大",
]
#: 单字功能字：只用来判断候选里还剩几个"实字"，**不参与切分**
#: （把"会"当分隔符会把"国常会/证监会/美联储"拆坏）
FUNC_CHARS = set("的了着吗呢吧啊我你他它们是在有就也都要想让去上下里对从与和及"
                 "把被给到过这那个还会能更最很不没该其而且或之以为于")

_SEG_RE = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]+")


def _keep(word: str) -> bool:
    """候选能不能当关键词：去掉功能单字后至少还剩 2 个实字。"""
    if len(word) < 2 or word in STOPWORDS:
        return False
    core = "".join(ch for ch in word if ch not in FUNC_CHARS)
    return len(core) >= 2


def split_keywords(sentence: str) -> List[str]:
    """把一句话切成检索关键词（本地过滤，多切几个不加钱）。

    · 按标点/空白切 clause，整段不动，避免把「国常会」拆成「国常」+「后A股」
    · ≤6 字：整段；5-6 字再加前 3 / 后 3（"国常会后A股" → 国常会）
    · >6 字：3-gram 滑窗，逐个过 _keep() 筛掉纯功能组合
    """
    out: List[str] = []
    for seg in _SEG_RE.findall(sentence):
        if len(seg) <= 6:
            out.append(seg)
            if len(seg) in (5, 6):
                out.extend([seg[:3], seg[-3:]])
        else:
            out.extend(seg[i:i + 3] for i in range(len(seg) - 2))

    dedup: List[str] = []
    for kw in out:
        if _keep(kw) and kw not in dedup:
            dedup.append(kw)
    if not dedup:
        dedup = [sentence[:12]]
    return dedup[:16]


def _cmd_json(cmd: str, what: str = "命令") -> Any:
    """跑一条命令取 JSON：起不来/超时/非 JSON 都明说，不猜。"""
    try:
        proc = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        print(f"{what}超时（>120s）", file=sys.stderr)
        return None
    except (OSError, ValueError) as exc:
        print(f"{what}起不来：{type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    if proc.returncode != 0:
        print(f"{what}退出码 {proc.returncode}：{(proc.stderr or '')[:160]}", file=sys.stderr)
        return None
    try:
        return json.loads(proc.stdout)
    except ValueError:
        text = proc.stdout.strip()
        if text:
            print(f"{what}的 stdout 不是 JSON，按纯文本用", file=sys.stderr)
        return text or None


def _slug(sentence: str, limit: int = 20) -> str:
    clean = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", sentence)
    return (clean[:limit] or "topic")


def _seat_note(raw: Any, kind: str) -> str:
    """两个工具席的状态一句话：跳过 / 未产出 / 正常，别让读者以为跑了却没结果。

    这里只写状态，不重算任何数 —— 具体数字由报告正文那一节负责（可复算原则）。
    """
    if not isinstance(raw, dict) or not raw:
        return "未跑"
    if raw.get("skipped"):
        return f"跳过（{raw.get('reason') or '未给入参'}）"
    if raw.get("degraded") or raw.get("ok") is False:
        return f"未产出（{raw.get('reason') or '原因未给'}）"
    if kind == "study":
        return (f"{len(raw.get('baskets') or [])} 个篮子 × "
                f"{len(raw.get('windows') or [])} 个窗口"
                f"（事件日 {raw.get('event_day') or '—'}）")
    comp = raw.get("compose") or {}
    if comp.get("dominant"):
        return f"主导读法 {comp.get('dominant')}（{comp.get('dominant_share')}）"
    return "已产出（无主导读法）"


def build_parser() -> argparse.ArgumentParser:
    """run_topic 的参数表：`main()` 与测试共用，测试据此断言这些参数认得，不用真跑一局。"""
    ap = argparse.ArgumentParser(description="一句话跑一局侦探团，报告落到 out/")
    ap.add_argument("sentence", nargs="+", help="一句话议题，例：\"国常会后A股是否开始构筑底部\"")
    ap.add_argument("--keywords", default="", help="可选：手工关键词（逗号分隔），给了就不再自动切")
    ap.add_argument("--rounds", type=int, default=3, help="轮数，默认 3")
    ap.add_argument("--hours", type=float, default=30, help="新闻回溯小时数，默认 30")
    ap.add_argument("--pages", type=int, default=3, help="新浪 7x24 翻几页，默认 3")
    ap.add_argument("--evidence", default=None, help="证据包 JSON（行情自己算好后放这里）")
    ap.add_argument("--market-cmd", default=None,
                    help="行情命令：stdout 回 {\"market\": {...}} 或 market 字典；"
                         "行情由你的 agent/命令出，不经新闻")
    ap.add_argument("--since", default=None,
                    help="新闻起点（YYYY-MM-DD 或 'YYYY-MM-DD HH:MM'）；给了就按它算窗口，"
                         "避免搜到去年的新闻")
    ap.add_argument("--calendar", default=None,
                    help="事件日历：JSON 文件路径，或直接给一段文本"
                         "（指数调仓 / 期权到期 / 重要数据发布）")
    ap.add_argument("--calendar-cmd", default=None,
                    help="日历命令：stdout 回 JSON 列表（date/event/note）或纯文本")
    ap.add_argument("--events", action="store_true",
                    help="就地跑事件官（EventOfficer）：按日期规则推出未来几天的预定事件，"
                         "标 fact / inferred 并并进日历；0 token")
    ap.add_argument("--horizon", type=int, default=30,
                    help="事件官往后看几天，默认 30（一个月：财报窗口要能扫到）")
    ap.add_argument("--earnings", dest="earnings", action="store_true", default=True,
                    help="默认开：财报日历（美股 / A 股两路，前后各一个月）")
    ap.add_argument("--no-earnings", dest="earnings", action="store_false",
                    help="关掉财报日历（只跑机制类事件官）")
    ap.add_argument("--datahub-path", default=None,
                    help="datahub-multi-tier 仓库路径：财报日历走它的 api.py query")
    ap.add_argument("--earnings-back", type=int, default=30,
                    help="财报日历往前看几天，默认 30")
    ap.add_argument("--earnings-ahead", type=int, default=30,
                    help="财报日历往后看几天，默认 30（云厂商 capex 窗口在 1 月底—2 月初）")
    ap.add_argument("--today", default=None,
                    help="基准日 YYYY-MM-DD：事件官按它推日历，新闻的「当天公布」也按它判（回放过去用）")
    ap.add_argument("--no-same-day", dest="no_same_day", action="store_true",
                    help="不按「必须当天公布」过滤宏观数据关键词（默认过滤：GDP/CPI/PPI/M2…）")
    ap.add_argument("--scan-all", action="store_true",
                    help="不给关键词，扫全池（只把标题清单喂进去，由模型自己找事件）")
    ap.add_argument("--no-fetch", action="store_true",
                    help="不调 fetch_news（用 --evidence 或 --news）")
    ap.add_argument("--news", default="", help="直接给新闻正文")
    ap.add_argument("--out-dir", default=str(OUT_DIR), help="报告目录，默认 examples/detective_panel/out")
    # 工具席入参：与 run_once 同名同义，组装口径共用 `tool_seat_params`
    # （issue #106 待定 5：run_topic 与 run_once 同步，别各写一份）
    ap.add_argument("--prices", default=None,
                    help="价格 JSON：{symbol: [{date, close}, ...]}（缺它事件研究不跑）")
    ap.add_argument("--baskets", default=None,
                    help="篮子 JSON：{篮子名: [symbol...]} 或 {篮子名: {symbols, weights}}")
    ap.add_argument("--event-day", default=None,
                    help="事件日 YYYY-MM-DD；不许用今天顶替（那是事后看图，不是事件研究）")
    ap.add_argument("--benchmark", default=None,
                    help="基准 symbol；省略按篮子成分等权")
    ap.add_argument("--history-events", default=None,
                    help="历史同类事件日 JSON 数组（给了才算历史分位）")
    ap.add_argument("--factors", default=None,
                    help="因子价格 JSON（给了才能做残差分解）")
    ap.add_argument("--decompose", action="store_true", help="对每个篮子做因子回归分解")
    ap.add_argument("--scenarios", default=None,
                    help="情形 JSON：[{id,label,prob,weights:{读法:权重}}]")
    ap.add_argument("--scenario-delta", type=float, default=0.1,
                    help="敏感性：情形概率 ±delta，默认 0.1")
    ap.add_argument("--scenario-before", default=None,
                    help="起点权重 JSON（给了就做「相对起点」对比）")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    sentence = " ".join(args.sentence).strip()
    if args.scan_all:
        os.environ["PANEL_SCAN_ALL"] = "1"
    keywords = args.keywords.strip() or (
        "" if args.scan_all else ", ".join(split_keywords(sentence)))

    news_cmd = None
    if not args.no_fetch:
        fetch = PANEL_DIR / "fetch_news.py"
        news_cmd = (f'"{sys.executable}" "{fetch}" '
                    f"--hours {args.hours:g} --pages {args.pages}")
        if args.since:
            news_cmd += f' --since "{args.since}"'

    sys.path.insert(0, str(ROOT))
    from examples.detective_panel.run_once import run, tool_seat_params  # noqa: E402

    # 证据包：--evidence 打底，日历（--calendar / --calendar-cmd）并进去
    evidence_obj: Dict[str, Any] = {}
    if args.evidence:
        try:
            loaded = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                evidence_obj = loaded
            else:
                print("证据包不是 JSON 对象，忽略 --evidence", file=sys.stderr)
        except (OSError, ValueError) as exc:
            print(f"证据包读不了（{exc}），忽略 --evidence", file=sys.stderr)
    calendar: Any = None
    if args.calendar_cmd:
        calendar = _cmd_json(args.calendar_cmd, "日历命令")
    if args.calendar:
        maybe_file = Path(args.calendar)
        if maybe_file.is_file():
            raw = maybe_file.read_text(encoding="utf-8")
            try:
                calendar = json.loads(raw)
            except ValueError:
                calendar = raw
        else:
            calendar = args.calendar
    if isinstance(calendar, dict) and isinstance(calendar.get("events"), list):
        calendar = calendar["events"]        # {"events": [...]} / {"calendar": [...]} 包裹也认
    if isinstance(calendar, dict) and isinstance(calendar.get("calendar"), list):
        calendar = calendar["calendar"]

    # 事件官：新闻里通常一条都没有，只能靠日期规则推。0 token，就地跑。
    events_note = "未开（加 --events 才推预定事件）"
    if args.events:
        try:
            from multi_agent.frameworks.events import EventOfficer   # noqa: E402
            scan = EventOfficer(today=args.today, horizon_days=args.horizon).scan()
            found = list(scan.get("events") or [])
            counts = (scan.get("meta") or {}).get("counts") or {}
            base = calendar if isinstance(calendar, list) else (
                [calendar] if calendar else [])
            calendar = base + [{
                "date": e.get("date"),
                "event": e.get("event"),
                # note 进 prompt：让模型看见这是 fact 还是 inferred、凭什么
                "note": f"{e.get('kind')}｜{str(e.get('basis') or '')[:60]}",
            } for e in found]
            events_note = (f"{len(found)} 条（fact {counts.get('fact', 0)} / "
                           f"inferred {counts.get('inferred', 0)}，"
                           f"基准日 {scan['meta']['today']}，看 {args.horizon} 天）")
            if not found:
                events_note += "　⚠ 规则表没命中任何事件"
            for e in found:
                print(f"  事件 {e.get('date')}  [{e.get('kind')}]  "
                      f"{str(e.get('event') or '')[:50]}", file=sys.stderr)
            for err in (scan.get("meta") or {}).get("errors") or []:
                print(f"  ! 事件官：{err}", file=sys.stderr)
        except Exception as exc:                 # noqa: BLE001 - 事件官坏了不该拦报告
            events_note = f"失败（{type(exc).__name__}: {exc}），按无日历继续"
            print(f"事件官失败：{type(exc).__name__}: {exc}", file=sys.stderr)

    # 财报日历：默认开。美东披露日与 A 股预约披露日各走一路，
    # 前后各一个月——云厂商 capex 窗口在 1 月底—2 月初，视野短了扫不到。
    earnings_note = "未开（--no-earnings）"
    if args.earnings:
        fetcher = PANEL_DIR / "fetch_earnings.py"
        base_day = args.today or datetime.now().strftime("%Y-%m-%d")
        cmd = (f'"{sys.executable}" "{fetcher}" --today "{base_day}" '
               f"--back {args.earnings_back} --ahead {args.earnings_ahead} "
               f"--market all")
        if args.datahub_path:
            cmd += f' --source datahub --datahub-path "{args.datahub_path}"'
        else:
            cmd += " --source akshare"
        got: Any = None
        try:
            got = _cmd_json(cmd, "财报日历")
        except Exception as exc:                  # noqa: BLE001 - 取不到不该拦报告
            earnings_note = f"失败（{type(exc).__name__}: {exc}）"
            print(f"财报日历失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        if isinstance(got, dict):
            evs = [e for e in (got.get("events") or []) if isinstance(e, dict)]
            meta = got.get("meta") or {}
            counts = meta.get("counts") or {}
            earnings_note = (f"{len(evs)} 条（{meta.get('today') or base_day} 基准，"
                             f"前后各 {args.earnings_back}/{args.earnings_ahead} 天；"
                             f"事实 {counts.get('fact', 0)} / 窗口 {counts.get('window', 0)}）")
            if meta.get("degraded"):
                earnings_note += f"　⚠ 数据源未通（{'; '.join(meta.get('errors') or [])[:80]}）"
            if evs:
                head = calendar if isinstance(calendar, list) else (
                    [calendar] if calendar else [])
                calendar = head + [{
                    "date": e.get("date"),
                    "event": e.get("event"),
                    "note": f"{e.get('kind')}｜{e.get('market')}｜"
                            f"{str(e.get('verify') or '')[:60]}",
                } for e in evs]
            evidence_obj["earnings"] = evs
            evidence_obj["verifications"] = got.get("verifications") or []

    if calendar:
        evidence_obj["calendar"] = calendar
    ev_path = args.evidence
    if evidence_obj:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        ev_path = str(out_dir / "_evidence.tmp.json")
        Path(ev_path).write_text(json.dumps(evidence_obj, ensure_ascii=False),
                                 encoding="utf-8")
    cal_raw = evidence_obj.get("calendar")
    cal_count = (len(cal_raw) if isinstance(cal_raw, (list, tuple))
                 else 1 if cal_raw else 0)

    print(f"议题：{sentence}")
    print(f"关键词：{keywords}")
    print(f"取数：{news_cmd or '（跳过，用 --evidence / --news）'}")
    win_from = (args.since or
                (datetime.now() - timedelta(hours=args.hours)).strftime("%Y-%m-%d %H:%M"))
    win_note = f"--since {args.since}" if args.since else f"最近 {args.hours:g} 小时"
    print(f"新闻窗口：{win_from} → 现在（{win_note}）")
    print(f"行情：{('命令注入 ' + args.market_cmd) if args.market_cmd else '未提供（纯新闻判断）'}")
    print(f"日历：{cal_count} 条" if cal_count else "日历：未提供（不凭记忆补日期）")
    print(f"事件官：{events_note}")
    print(f"财报日历：{earnings_note}")

    # 工具席入参：与 run_once 同一套组装口径 —— 文件读不动当场退出，
    # 免得 debate 跑完、钱花了才发现 --prices 路径写错。
    seat = tool_seat_params(args)
    print(f"事件研究入参：{'齐（跑）' if seat['event_study'] else '未给（跳过，不猜）'}")
    print(f"情景合成入参：{'齐（跑）' if seat['scenario'] else '未给（跳过）'}")

    result = run(sentence, news=args.news, evidence_path=ev_path,
                 rounds=args.rounds, keywords=keywords, news_cmd=news_cmd,
                 market_cmd=args.market_cmd, today=args.today,
                 same_day=not args.no_same_day,
                 event_study=seat["event_study"], scenario=seat["scenario"])

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    path = out_dir / f"{stamp}-{_slug(sentence)}.md"
    news_stat = result.get("news") or {}
    dropped = news_stat.get("same_day_dropped")
    hit_line = (f"未命中（{news_stat.get('reason')}）" if news_stat.get("degraded")
                else f"命中 {news_stat.get('kept')} / 扫描 {news_stat.get('scanned')}"
                     + (f"（当天过滤丢弃 {dropped} 条）" if dropped else ""))
    market_note = (("命令注入 " + args.market_cmd) if args.market_cmd
                   else "未提供（纯新闻判断）")
    calendar_note = f"{cal_count} 条" if cal_count else "未提供（不凭记忆补日期）"
    model_note = os.environ.get("LLM_MODEL") or "按 config/llm.json 的 profiles"
    header = (f"<!-- 议题：{sentence}\n"
              f"     关键词：{keywords}\n"
              f"     新闻窗口：{win_from} → 现在（{win_note}）；{hit_line}\n"
              f"     行情：{market_note}\n"
              f"     日历：{calendar_note}\n"
              f"     事件官：{events_note}\n"
              f"     财报日历：{earnings_note}\n"
              # 两席状态进报告头：读者一眼能看出「跑了没、出没出数」，
              # 不用翻正文找那一节
              f"     事件研究：{_seat_note(result.get('event_study'), 'study')}\n"
              f"     情景合成：{_seat_note(result.get('scenario'), 'scenario')}\n"
              f"     模型：{model_note}（三档：detective_fast / detective_deep / judge_pro）\n"
              f"     模拟：{'是（未配端点，结论不作数）' if result['simulated'] else '否'} -->\n\n")
    path.write_text(header + (result["markdown"] or "（未生成报告）"), encoding="utf-8")

    s, p = result["stats"], result["panel"]
    print("=" * 60)
    print(f"发言：{s['calls']} 次模型调用 / {p.get('rounds')} 轮 / "
          f"{len(p.get('transcript') or [])} 条")
    print(f"裁决：{p.get('decision')}（{p.get('stopped_reason')}）"
          + ("  ⚠ 含模拟发言，不作数" if result["simulated"] else ""))
    print(f"事件研究：{_seat_note(result.get('event_study'), 'study')}")
    print(f"情景合成：{_seat_note(result.get('scenario'), 'scenario')}")
    print(f"token：输入 ≈{s['in']:,} / 输出 ≈{s['out']:,}")
    print(f"花费：空闲约 {result['cost_off']['total_yuan']:.4f} 元 / "
          f"高峰约 {result['cost_peak']['total_yuan']:.4f} 元（估算非账单）")
    print(f"报告：{path}")
    print("=" * 60)
    print(f"out/ 最近的文件：")
    for f in sorted(out_dir.glob("*.md"))[-5:]:
        print(f"  {f.name}  {f.stat().st_size} B")
    return 0


if __name__ == "__main__":
    sys.exit(main())