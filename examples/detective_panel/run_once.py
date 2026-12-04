"""一局跑完就退出：不需要单独起 Hub，也不需要配 MCP。

给手机 / 没有终端的场景用：把这一条命令交给 DSH 执行即可。

    # 关键词进，框架自己取数（取数命令由你给，私有数据源不进公开仓）
    NEWS_FETCH_CMD='python -m 你的取数模块 --json' \
    python examples/detective_panel/run_once.py \
        --topic "国常会后A股是否开始构筑底部" \
        --keywords "国常会,逆周期,构筑底部"

    # 或者把搜索 MCP 挂成 search 能力，让检索官去调
    python examples/detective_panel/run_once.py --topic "..." --keywords "国常会" \
        --search-mcp "<搜索 MCP 启动命令>"

    # 已经有新闻池文件 / 只想粘正文
    NEWS_FEED_FILE=/tmp/news.json python examples/detective_panel/run_once.py --topic "..." --keywords "国常会"
    python examples/detective_panel/run_once.py --topic "..." --news "要点……"

检索发生在框架内：`news/collect` 拿关键词，按四级取数（`search/*` 能力 → 取数命令
→ 新闻池文件 → 粘贴正文），命中过滤与去重都在框架里做，调用方只递关键词。

它做五件事，然后退出：
1. 内存里起 Hub + worker（不占端口、不留进程）
2. 有关键词就先检索 → 组装证据包（取不到就明说，不编造）
3. 跑 `debate/run`（默认只派配置里的分析师；要正/反辩手用 `panel_params(..., with_debaters=True)`）
4. 拼 Markdown 报告
5. 按实际 token 用量算出这一局花了多少钱（DeepSeek Flash 峰谷两档）
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from multi_agent.client import AgentRuntime          # noqa: E402
from multi_agent.integrations import llm as llm_layer  # noqa: E402
from multi_agent.mcp import MCPAgent                  # noqa: E402
from multi_agent.server import HubServer              # noqa: E402

from examples.detective_panel.project import (       # noqa: E402
    EVENT_STUDY, NEWS_ACTION, NEWS_CAP, REPORT_ACTION, REPORT_CAP, SCENARIO,
    VERIFIER,
    install, load_evidence, panel_params)

TOKEN = "local-once"

#: DeepSeek Flash 系列单价（元 / 百万 token），2026-09-10 12:00 起的空闲时段口径：
#: 输入（缓存未命中）1 元、输出 4 元；高峰时段（工作日 9-12、14-18）翻倍。
#: 价格会变，跑前按官方价格页核对；这里只用来给量级。
FLASH_PRICE = {"off": (1.0, 4.0), "peak": (2.0, 8.0)}


def _merge_news(evidence: Dict[str, Any], news: str,
                digest: str = "", meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把检索结果/粘贴正文塞进证据包；不动行情字段（那些必须靠取数补，不能靠新闻猜）。"""
    ev = dict(evidence or {})
    event = dict(ev.get("event") or {})
    text = (digest or "").strip() or news.strip()
    if text:
        event["news_digest"] = text[:8000]
    if meta:
        event["news_meta"] = meta
    if text:
        event.setdefault("source", "框架内检索（news/collect）" if digest
                         else "调用方粘贴，未经二次核验")
    ev["event"] = event
    ev.setdefault("note", "行情字段若仍为 null，结论只代表「基于新闻的判断」，不含技术面")
    return ev


def _load_market(cmd: str) -> Optional[Dict[str, Any]]:
    """行情由调用方的命令 / market agent 出（不经新闻）。

    stdout 回 `{"market": {...}}` 或直接一个 market 字典；解析不了就明说、不编。
    """
    try:
        proc = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        print("行情命令超时（>180s）", file=sys.stderr)
        return None
    except (OSError, ValueError) as exc:
        print(f"行情命令起不来：{type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    if proc.returncode != 0:
        print(f"行情命令退出码 {proc.returncode}：{(proc.stderr or '')[:160]}", file=sys.stderr)
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        print("行情命令的 stdout 不是 JSON", file=sys.stderr)
        return None
    if isinstance(data, dict) and isinstance(data.get("market"), dict):
        return data["market"]
    return data if isinstance(data, dict) else None


def _load_json_arg(path: Optional[str], what: str,
                   expect: Optional[str] = None) -> Optional[Any]:
    """CLI 里的 JSON 参数：给了就必须读得动，读不动当场退出。

    不这么做的后果很具体：先把 debate 跑完（花钱、花时间），最后才在工具席那步
    发现价格文件写错了——那属于流程设计的问题，不是数据的问题。

    `expect` 再校验顶层形状（`"dict"` / `"list"`）：形状错一样在跑 debate 前退出，
    而不是等工具席内部抛异常、最后被读成「0 个篮子」。
    """
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"{what} 读不到：{path}（{exc}）") from exc
    except ValueError as exc:
        raise SystemExit(f"{what} 不是合法 JSON：{path}（{exc}）") from exc
    if expect == "dict" and not isinstance(data, dict):
        raise SystemExit(f"{what} 顶层必须是 JSON 对象 {{...}}：{path}")
    if expect == "list" and not isinstance(data, list):
        raise SystemExit(f"{what} 顶层必须是 JSON 数组 [...]：{path}")
    return data


def add_tool_seat_args(ap: argparse.ArgumentParser) -> None:
    """注册两个工具席的输入参数（run_once / run_topic 共用同一份定义）。

    共用不是为了省几行代码：两条 CLI 若各自解析同一份 JSON，最容易出现
    「run_once 报错、run_topic 静默跳过」这种同一份数据两种结果的分叉。
    """
    ap.add_argument("--prices", default=None,
                    help="价格 JSON：{symbol: [{date, close}]}（事件研究用）")
    ap.add_argument("--baskets", default=None,
                    help="篮子 JSON：{篮子名: [symbol...]} 或 {篮子名: {symbols, weights}}")
    ap.add_argument("--event-day", default=None,
                    help="事件日 YYYY-MM-DD（交易日；不许省略成今天）")
    ap.add_argument("--benchmark", default=None, help="基准代码；省略=篮子成分等权")
    ap.add_argument("--history-events", default=None,
                    help="历史同类事件日 JSON 数组（给了才算历史分位）")
    ap.add_argument("--factors", default=None, help="因子价格 JSON（给了才能做残差分解）")
    ap.add_argument("--decompose", action="store_true", help="对每个篮子做因子回归分解")
    ap.add_argument("--scenarios", default=None,
                    help="情形 JSON：[{id,label,prob,weights:{读法:权重}}]")
    ap.add_argument("--scenario-delta", type=float, default=0.1,
                    help="敏感性：情形概率 ±delta，默认 0.1")
    ap.add_argument("--scenario-before", default=None,
                    help="起点权重 JSON（给了就做「相对起点」对比）")


def tool_seat_params(args: argparse.Namespace
                     ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """CLI 参数 → 两个席位要的 payload；文件读不动/形状不对当场 SystemExit。

    返回 `(event_study, scenario)`：没给就是 `None`（run() 里落成 skipped，
    报告写「未运行」）。只给部分事件研究输入时，情景合成仍是 `None`——
    不给半套参数，也不拿默认值替调用方补。
    """
    es_params: Dict[str, Any] = {}
    prices = _load_json_arg(args.prices, "价格文件", expect="dict")
    if prices is not None:
        es_params["prices"] = prices
    baskets = _load_json_arg(args.baskets, "篮子文件", expect="dict")
    if baskets is not None:
        es_params["baskets"] = baskets
    if getattr(args, "event_day", None):
        es_params["event_day"] = args.event_day
    if getattr(args, "benchmark", None):
        es_params["benchmark"] = args.benchmark
    history = _load_json_arg(args.history_events, "历史事件文件", expect="list")
    if history is not None:
        es_params["history_events"] = history
    factors = _load_json_arg(args.factors, "因子价格文件", expect="dict")
    if factors is not None:
        es_params["factors"] = factors
    if getattr(args, "decompose", False):
        es_params["decompose"] = True

    sc_params: Dict[str, Any] = {}
    cases = _load_json_arg(args.scenarios, "情形文件", expect="list")
    if cases is not None:
        sc_params["scenarios"] = cases
        sc_params["delta"] = args.scenario_delta
        before = _load_json_arg(args.scenario_before, "起点权重文件", expect="dict")
        if before is not None:
            sc_params["before"] = before
    return (es_params or None, sc_params or None)


def print_tool_seat_state(out: Dict[str, Any]) -> None:
    """终端摘要：跳过 / 未产出 / 产出，三种状态分开打印（报告里也分开）。"""
    es = (out or {}).get("event_study") or {}
    if es.get("skipped"):
        print(f"事件研究：跳过（{es.get('reason')}）")
    elif es.get("degraded") or es.get("ok") is False:
        print(f"事件研究：未产出（{es.get('reason') or '原因未给'}）")
    else:
        print(f"事件研究：{len(es.get('baskets') or [])} 个篮子 × "
              f"{len(es.get('windows') or [])} 个窗口（事件日 {es.get('event_day')}）")
    sc = (out or {}).get("scenario") or {}
    if sc.get("skipped"):
        print(f"情景合成：跳过（{sc.get('reason')}）")
    elif sc.get("degraded") or sc.get("ok") is False:
        print(f"情景合成：未产出（{sc.get('reason') or '原因未给'}）")
    else:
        comp = sc.get("compose") or {}
        print(f"情景合成：主导读法 {comp.get('dominant')}"
              f"（权重 {comp.get('dominant_share')}）")


def _seat(worker: Any, capability: str, action: str, payload: Dict[str, Any],
          timeout_s: int, label: str) -> Dict[str, Any]:
    """调一个工具席；**失败一律落成 degraded 结果，绝不返回空 dict 冒充成功**。

    调用方（CLI / 报告）只认 `skipped` / `degraded` / `ok` 三个字段。以前任务失败或
    抛异常时只往 stderr 打一行、返回值还是 `{}`，打印出来就成了「0 个篮子 × 0 个窗口」，
    看起来像跑成功了。这里统一收敛成 `{"ok": False, "degraded": True, "reason": ...}`。
    """
    try:
        task = worker.client.submit(capability, action, dict(payload),
                                    wait=True, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001 - 工具席失败不拦报告
        reason = f"{label}失败：{type(exc).__name__}: {exc}"
        print(reason, file=sys.stderr)
        return {"ok": False, "degraded": True, "reason": reason}
    if isinstance(task, dict) and task.get("state") == "succeeded":
        out = task.get("result")
        if not isinstance(out, dict):
            reason = f"{label}返回 {type(out).__name__}，不是 dict"
            print(reason, file=sys.stderr)
            return {"ok": False, "degraded": True, "reason": reason}
        if out.get("degraded") or out.get("ok") is False:
            print(f"{label}未产出：{out.get('reason') or '原因未给'}", file=sys.stderr)
        return out
    err = (task or {}).get("error") if isinstance(task, dict) else "任务失败"
    reason = f"{label}未产出：{err}"
    print(reason, file=sys.stderr)
    return {"ok": False, "degraded": True, "reason": reason}


def _wrap_token_counter() -> Tuple[Dict[str, int], Any]:
    """包一层 llm.chat，只为统计这一局用了多少 token（不改任何行为）。"""
    stats = {"calls": 0, "in": 0, "out": 0}
    orig = llm_layer.chat

    def patched(params: Optional[Dict[str, Any]] = None,
                ctx: Optional[Dict[str, Any]] = None,
                caller: Any = None) -> Dict[str, Any]:
        res = orig(params, ctx, caller)
        p = params or {}
        stats["calls"] += 1
        stats["in"] += int(len(str(p.get("prompt") or "")) * 0.75)
        stats["out"] += int(len(str((res or {}).get("text") or "")) * 0.75)
        return res

    llm_layer.chat = patched          # type: ignore[assignment]
    return stats, orig


def _cost(stats: Dict[str, int], tier: str) -> Dict[str, float]:
    pin, pout = FLASH_PRICE.get(tier, FLASH_PRICE["off"])
    return {"input_yuan": stats["in"] / 1e6 * pin,
            "output_yuan": stats["out"] / 1e6 * pout,
            "total_yuan": stats["in"] / 1e6 * pin + stats["out"] / 1e6 * pout}


def run(topic: str, news: str = "", news_file: Optional[str] = None,
        evidence_path: Optional[str] = None, rounds: int = 3,
        models: Optional[Dict[str, str]] = None,
        keywords: str = "", search_mcp: Optional[str] = None,
        search_via: str = "search", search_action: str = "search",
        news_cmd: Optional[str] = None,
        market_cmd: Optional[str] = None,
        today: Optional[str] = None, same_day: bool = True,
        event_study: Optional[Dict[str, Any]] = None,
        scenario: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    text = news
    # 无关键词扫全池：run_topic --scan-all 会设 PANEL_SCAN_ALL=1（给不出关键词时用）
    scan_all = os.environ.get("PANEL_SCAN_ALL") == "1"
    if news_file:
        try:
            text = Path(news_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"新闻文件读不到（{exc}），继续用内联 --news 的内容", file=sys.stderr)

    if news_cmd:
        os.environ["NEWS_FETCH_CMD"] = news_cmd

    evidence = load_evidence(evidence_path)
    if market_cmd:
        got_market = _load_market(market_cmd)
        if got_market:
            ev = dict(evidence or {})
            merged = dict(ev.get("market") or {})
            merged.update({k: v for k, v in got_market.items() if v is not None})
            ev["market"] = merged
            evidence = ev
            print(f"行情来自命令：{len(merged)} 个字段"
                  f"（as_of={merged.get('as_of') or '未给'}）")
    project = install(search_via=search_via, search_action=search_action)
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()

    searcher: Optional[MCPAgent] = None
    if search_mcp:
        searcher = MCPAgent(srv.url, "panel-searcher", shlex.split(search_mcp),
                            token=TOKEN, prefix=search_via, concurrency=2)
        info = searcher.start()
        print(f"已挂搜索 MCP → {search_via}/*：{info.get('tools')}")

    worker = AgentRuntime(srv.url, "panel-once", project.manifests(),
                          token=TOKEN, concurrency=8, poll_wait=1)
    project.register(worker)

    stats, orig_chat = _wrap_token_counter()
    worker.start()
    news_info: Dict[str, Any] = {}
    try:
        if keywords or scan_all:
            task = worker.client.submit(
                NEWS_CAP, NEWS_ACTION,
                {"keywords": keywords, "limit": 80 if scan_all else 12,
                 "via": search_via, "cmd": news_cmd or "", "scan_all": scan_all,
                 "today": today or "", "same_day": same_day},
                wait=True, timeout_s=240)
            payload = (task or {}).get("result") if isinstance(task, dict) else None
            if isinstance(task, dict) and task.get("state") == "succeeded" \
                    and isinstance(payload, dict):
                if payload.get("degraded"):
                    news_info = {"degraded": True, "reason": payload.get("reason")}
                    print(f"检索未命中：{payload.get('reason')}"
                          f"（如给了 --news 将退回粘贴内容）", file=sys.stderr)
                else:
                    news_info = {"source": payload.get("source"),
                                 "keywords": payload.get("keywords"),
                                 "scanned": payload.get("scanned"),
                                 "kept": payload.get("kept"),
                                 "same_day_dropped": payload.get("same_day_dropped"),
                                 "same_day_keywords": payload.get("same_day_keywords"),
                                 "today": payload.get("today"),
                                 "stale": payload.get("stale")}
                    evidence = _merge_news(evidence, text, payload.get("digest") or "",
                                           news_info)
                    print(f"检索命中 {payload.get('kept')} 条"
                          f"（扫描 {payload.get('scanned')}，源 {payload.get('source')}）")
            else:
                news_info = {"degraded": True,
                             "reason": (task or {}).get("error")
                             if isinstance(task, dict) else "任务失败"}
                print(f"检索任务失败：{news_info['reason']}", file=sys.stderr)

        if not (evidence.get("event") or {}).get("news_digest") and text.strip():
            evidence = _merge_news(evidence, text, "", {"source": "调用方粘贴"})

        task = worker.client.submit("debate", "run",
                                    panel_params(topic, evidence, max_rounds=rounds,
                                                 models=models),
                                    wait=True, timeout_s=600)
        if not isinstance(task, dict) or task.get("state") != "succeeded":
            raise RuntimeError(f"debate/run 失败：{(task or {}).get('error')}")
        panel = task.get("result") or {}
        if isinstance(panel, dict) and panel.get("ok") is False:
            raise RuntimeError(f"debate/run 失败：{panel.get('error') or '未知错误'}")

        # 验证官：不进 debate 席位，只把发言里的证伪条件排到财务日历上。
        # 它坏了不该拦报告——排不出验证点属于内容缺口，不是流程失败。
        verifications: Dict[str, Any] = {}
        try:
            vtask = worker.client.submit(
                VERIFIER["capability"], VERIFIER["action"],
                {"evidence": evidence, "panel": panel, "today": today or ""},
                wait=True, timeout_s=120)
            if isinstance(vtask, dict) and vtask.get("state") == "succeeded":
                verifications = vtask.get("result") or {}
                print(f"验证点：{len((verifications or {}).get('verifications') or [])} 条")
            else:
                err = (vtask or {}).get("error") if isinstance(vtask, dict) else "任务失败"
                print(f"验证官未产出：{err}", file=sys.stderr)
        except Exception as exc:                      # noqa: BLE001 — 不让它拖垮报告
            print(f"验证官失败：{type(exc).__name__}: {exc}", file=sys.stderr)

        # 事件研究官：算「事件发生后各篮子怎么走、超额多少」。价格与篮子由调用方注入，
        # 缺任何一项都不硬算——拿今天顶替事件日就是事后看图，不是事件研究。
        # 失败/异常由 `_seat` 收敛成 degraded 结果，别让空 dict 被打印成「0 个篮子」。
        study: Dict[str, Any] = (
            _seat(worker, EVENT_STUDY["capability"], EVENT_STUDY["action"],
                  dict(event_study), 180, "事件研究官")
            if event_study else
            {"skipped": True,
             "reason": "未给 --prices / --baskets / --event-day，事件研究不跑（不猜）"})
        if not study.get("skipped") and not study.get("degraded") \
                and study.get("ok") is not False:
            print(f"事件研究：{len(study.get('baskets') or [])} 个篮子 × "
                  f"{len(study.get('windows') or [])} 个窗口")

        # 情景合成官：情形概率 × 读法权重 → 合成 + 敏感性。纯算术，不取数、不调模型。
        scen: Dict[str, Any] = (
            _seat(worker, SCENARIO["capability"], SCENARIO["action"],
                  dict(scenario), 120, "情景合成官")
            if scenario else
            {"skipped": True, "reason": "未给 --scenarios，情景合成不跑"})
        if not scen.get("skipped") and not scen.get("degraded") \
                and scen.get("ok") is not False:
            dom = (scen.get("compose") or {}).get("dominant")
            print(f"情景合成：主导读法 {dom}"
                  f"（{(scen.get('compose') or {}).get('dominant_share')}）")

        rep = worker.client.submit(REPORT_CAP, REPORT_ACTION,
                                   {"topic": topic, "panel": panel,
                                    "evidence": evidence,
                                    "verifications": verifications,
                                    "event_study": study,
                                    "scenario": scen},
                                   wait=True, timeout_s=120)
        if not isinstance(rep, dict) or rep.get("state") != "succeeded":
            raise RuntimeError(f"report/build 失败：{(rep or {}).get('error')}")
        report = rep.get("result") or {}
    finally:
        worker.stop()
        if searcher is not None:
            searcher.stop()
        srv.stop()
        llm_layer.chat = orig_chat     # type: ignore[assignment]

    return {"panel": panel, "markdown": report.get("markdown") or "",
            "stats": stats, "news": news_info,
            "event_study": study, "scenario": scen,
            "cost_off": _cost(stats, "off"), "cost_peak": _cost(stats, "peak"),
            "simulated": any(str(t.get("text") or "").startswith("【模拟")
                             for t in (panel.get("transcript") or []))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="一局跑完就退出（无需起服务、无需 MCP）")
    ap.add_argument("--topic", required=True, help="议题，一句话")
    ap.add_argument("--keywords", default="",
                    help="关键词（逗号分隔）：由框架内的检索官去取数并过滤")
    ap.add_argument("--news-cmd", default=None,
                    help="取数命令：stdout 输出 JSON（数组或 {items:[...]}），"
                         "字段 title/text|summary/source/published_at/url")
    ap.add_argument("--search-mcp", default=None,
                    help="或把搜索 MCP 挂成 search 能力，例：--search-mcp \"npx -y xxx\"")
    ap.add_argument("--search-via", default="search", help="挂载后的能力名，默认 search")
    ap.add_argument("--search-action", default="search", help="该能力下要调的工具名，默认 search")
    ap.add_argument("--news", default="", help="直接给新闻正文（不检索时用）")
    ap.add_argument("--news-file", default=None, help="或给一个文本文件路径")
    ap.add_argument("--evidence", default=None, help="证据包 JSON（可选，给了就优先用）")
    ap.add_argument("--market-cmd", default=None,
                    help="行情命令：stdout 回 {\"market\": {...}} 或 market 字典"
                         "（行情由你的 agent/命令出，不经新闻）")
    ap.add_argument("--rounds", type=int, default=3, help="轮数，默认 3")
    ap.add_argument("--today", default=None,
                    help="判定「当天公布」的基准日 YYYY-MM-DD，默认今天（回放过去用）")
    ap.add_argument("--no-same-day", dest="no_same_day", action="store_true",
                    help="不按「必须当天公布」过滤宏观数据（默认过滤）")
    ap.add_argument("--models", action="append", default=[],
                    help="覆盖档位，形如 bear_memory=judge_pro，可重复")
    # ── 两个工具席的输入：给了就跑，不给就跳过（跳过原因写进结果，不猜）
    add_tool_seat_args(ap)
    args = ap.parse_args(argv)

    models = {}
    for item in args.models:
        if "=" in item:
            k, v = item.split("=", 1)
            models[k.strip()] = v.strip()

    # 工具席入参：文件先读、读不动/形状不对当场退出（别把 debate 跑完才发现路径写错）
    event_study, scenario = tool_seat_params(args)

    out = run(args.topic, args.news, args.news_file, args.evidence,
              args.rounds, models or None, args.keywords, args.search_mcp,
              args.search_via, args.search_action, args.news_cmd,
              args.market_cmd, today=args.today, same_day=not args.no_same_day,
              event_study=event_study, scenario=scenario)

    p, s = out["panel"], out["stats"]
    print("=" * 60)
    print(f"议题：{args.topic}")
    if out["news"]:
        n = out["news"]
        if n.get("degraded"):
            print(f"检索：未命中（{n.get('reason')}）")
        else:
            print(f"检索：{n.get('kept')} 条命中 / 扫描 {n.get('scanned')} / 源 {n.get('source')}")
    print(f"发言：{s['calls']} 次模型调用 / {p.get('rounds')} 轮 / "
          f"{len(p.get('transcript') or [])} 条发言")
    print(f"裁决：{p.get('decision')}（停止原因 {p.get('stopped_reason')}）")
    print_tool_seat_state(out)
    if out["simulated"]:
        print("⚠ 本轮含【模拟·未配模型】发言，结论不作数；把这些 Key 填好再跑：")
        print("   config/llm.local.json 的 detective_fast / detective_deep / judge_pro")
        print("   （模拟发言不计输出 token，所以下面「输出」为 0 属正常）")
    print("-" * 60)
    print(f"token 估算：输入 ≈{s['in']:,} / 输出 ≈{s['out']:,}")
    print(f"花费（DeepSeek Flash 空闲时段）：约 {out['cost_off']['total_yuan']:.4f} 元")
    print(f"花费（DeepSeek Flash 高峰时段）：约 {out['cost_peak']['total_yuan']:.4f} 元")
    print("（估算非账单：按字符×0.75 折算，缓存命中按未命中保守计）")
    print("=" * 60)
    print(out["markdown"] or "（未生成报告）")
    return 0 if p.get("decision") else 1


if __name__ == "__main__":
    sys.exit(main())