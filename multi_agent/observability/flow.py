"""消息流追踪 + 角色序列图（JPG）。

为什么单开一层
--------------
辩论跑完只留一份 Markdown，看不出“谁把什么交给了谁”。这里把一次运行拆成
`FlowTrace`（角色 + 消息 + 载荷摘要），再画成序列图：

    Trade Agent → Hub → EventScout → 数据源
    Trade Agent → Hub → Debate（N 席，可含行业分析师） → Judge → Reporter

用法
----
    from multi_agent.observability.flow import FlowTrace

    trace = FlowTrace.from_bundle(scan, market, debate, report_chars=len(md),
                                  topic="国常会后 A 股是否开始构筑底部")
    trace.save_json("flow_trace.json")
    trace.render("flow.jpg")

命令行（从一次运行的 trade_result.json 回放）：

    python -m multi_agent.observability.flow \
        --run-dir trade_out --out flow.jpg
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:                                    # 画图是可选能力：没装 Pillow 也能跑辩论
    from PIL import Image, ImageDraw, ImageFont
except ImportError:                     # pragma: no cover
    Image = ImageDraw = ImageFont = None  # type: ignore

HERE = Path(__file__).resolve().parent

#: 中文字体：仓库不再自带 2.5MB 字体，按以下顺序找；也可用 FLOW_FONT 指定
_FONT_CACHE: Path | None = None


def _font_path() -> Path:
    global _FONT_CACHE
    if _FONT_CACHE is not None:
        return _FONT_CACHE
    candidates = [
        os.environ.get("FLOW_FONT"),
        str(HERE / "NotoSansSC-Regular.ttf"),
        str(Path.home() / ".fonts" / "NotoSansSC-Regular.ttf"),
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            _FONT_CACHE = Path(cand)
            return _FONT_CACHE
    # 用户目录下常见布局：~/fonts/、~/<project>/fonts/；只扫常见模式，不递归全盘。
    for pattern in ("fonts/NotoSansSC-Regular.ttf", "*/fonts/NotoSansSC-Regular.ttf",
                    "fonts/NotoSansCJK-Regular.ttc", "*/fonts/NotoSansCJK-Regular.ttc"):
        for cand in sorted(Path.home().glob(pattern)):
            if cand.is_file():
                _FONT_CACHE = cand
                return _FONT_CACHE
    raise FileNotFoundError(
        "找不到中文字体：export FLOW_FONT=/path/to/NotoSansSC-Regular.ttf，"
        "或安装 Noto Sans CJK / 文泉驿微米黑")

#: 画布尺寸
W, H = 2400, 1660

#: 每个泳道一种颜色：跟 Debate 的那对往返用席位自己的颜色，一眼分清谁在说话
_FIXED_COLORS = {
    "trade": "#1d4ed8", "hub": "#475569", "events": "#0f766e",
    "sources": "#92400e", "handoff": "#6b7280", "debate": "#b91c1c",
    "supervisor": "#a16207", "report": "#047857",
}
_SEAT_COLORS = ["#7c3aed", "#0891b2", "#db2777", "#4d7c0f", "#4338ca", "#c2410c"]
#: 多场 debate 各自一种红/橙，和席位颜色不撞
_DEBATE_COLORS = ["#b91c1c", "#c2410c", "#9f1239", "#7c2d12"]

#: 颜色
C_BG = "#ffffff"
C_TITLE = "#0f172a"
C_SUB = "#64748b"
C_LINE = "#cbd5e1"
C_ACTOR = "#1e3a8a"
C_REQ = "#2563eb"
C_RET = "#16a34a"
C_SELF = "#9333ea"
C_NOTE = "#f59e0b"
C_BOX = "#f8fafc"
C_BORDER = "#e2e8f0"

#: 席位名缩写：图上泳道只有 ~120px 宽，必须短
_SEAT_WORDS = ("政策", "资金", "技术", "电子", "医药", "半导体", "军工", "消费",
               "估值", "盈利", "历史", "情绪")


def _seat_parts(name: str) -> Tuple[str, str]:
    """席位名 → (泳道短名, 角色)；角色只写“分析师/辩手/Worker”，不写正反方帽子。

    “分析师·电子” → (“电子”, “分析师”)；“正方·政策与基本面” → (“政策”, “辩手”)。
    """
    name = str(name or "席位").strip()
    side, _, rest = name.partition("·")
    if not rest:
        return name[:8], "Worker"
    word = next((w for w in _SEAT_WORDS if w in rest), rest[:4])
    if side == "分析师":
        return word, "分析师"
    if side in ("正方", "反方"):
        return word, "辩手"
    return f"{side}·{word}", "Worker"



@dataclass
class Msg:
    src: str
    dst: str
    label: str
    payload: str = ""
    kind: str = "request"          # request / return / self / note
    seq: int = 0
    loop: str = ""                 # 非空表示属于某个 loop 框（如 "round"）
    #: 这条线走的是什么通道：LLM（调模型，花钱）/ TCP（命令路由）/ 外网（抓取）/ 本地。
    #: 留空时由 `_channel_of()` 按 src/dst/kind 推断，图上线旁会画一个小标签。
    channel: str = ""


@dataclass
class FlowTrace:
    title: str
    subtitle: str
    actors: List[Tuple[str, str]]
    messages: List[Msg]
    notes: List[str] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)
    #: 本局花费：UsageLedger.summary() 的结果（rows / total / missing / currency）。
    #: 空表示端点没回 usage 或调用方没记账，图上就不画成本区块。
    cost: Dict[str, Any] = field(default_factory=dict)

    # ---------- 构建（views 模式：研究员观点 → 经理汇总 → 经理×质询方辩论 → 报告） ----------
    @classmethod
    def _views_trace(cls, scan: Dict[str, Any], market: Dict[str, Any],
                     debate: Dict[str, Any], report_chars: int, topic: str,
                     brief_chars: int, brief_truncated: bool) -> "FlowTrace":
        meta = scan.get("meta") or {}
        src = meta.get("sources") or {}
        date = scan.get("date") or meta.get("date") or ""
        keywords = meta.get("keywords") or []
        n_events = len(scan.get("events") or [])
        n_sched = len(scan.get("scheduled") or [])
        n_cal = len(scan.get("calendar") or [])
        triage = scan.get("triage") or {}
        views = debate.get("views") or []
        duel = debate.get("debate") or {}
        rounds = int(duel.get("rounds") or debate.get("rounds") or 1)
        decision = debate.get("decision")
        judge = str((debate.get("judge") or {}).get("text") or "")
        summary = str((debate.get("manager_summary") or {}).get("text") or "")
        spot = market.get("spot") or {}
        spot_txt = "、".join(f"{k}{v.get('chg_pct', 0):+.2f}%" for k, v in list(spot.items())[:4]) or "—"
        src_txt = " / ".join(f"{k} {v}" for k, v in src.items() if v) or "—"

        seat_lanes = []
        for i, v in enumerate(views):
            full = str(v.get("speaker") or f"研究员{i + 1}")
            short, role = _seat_parts(full)
            seat_lanes.append((f"seat{i + 1}", short, f"{short}\n({role})", full))

        actors = [
            ("trade", "Trade Agent\n/ Coordinator"),
            ("hub", "Hub\n(8787)"),
            ("events", "EventScout\n(事件官)"),
            *([("news", "News\n(新闻评估)")] if triage else []),
            ("sources", "数据源\n(6 源)"),
            ("handoff", "Handoff\n(送审/台账)"),
            *[(k, lab) for k, _, lab, _ in seat_lanes],
            ("supervisor", "Supervisor\n(经理)"),
            ("debate", "Debate\n(评议器)"),
            ("challenger", "Debate\n(质询方)"),
            ("audit", "审计/风控"),
            ("report", "Reporter\n(报告)"),
        ]

        msgs: List[Msg] = []
        if scan.get("date") or n_events:
            msgs += [
                Msg("trade", "hub", "submit events/scan",
                    f"date={date}；keywords={len(keywords)}；horizon=5", "request"),
                Msg("hub", "events", "派发 task", "capability=events / action=scan", "request"),
                Msg("events", "sources", "crawl(keyword, date)", "6 源并行；只收当天", "request"),
                Msg("sources", "events", "原始新闻",
                    f"{src_txt}；合计 {sum(src.values()) if src else '—'} 条", "return"),
                Msg("events", "events", "EventOfficer", "规则 + 事实 → 未来日历", "self"),
                Msg("events", "hub", "scan result",
                    f"events={n_events}；scheduled={n_sched}；calendar={n_cal}", "return"),
                Msg("hub", "trade", "events result", "digest + calendar + meta.sources", "return"),
            ]
        if triage:
            msgs += [
                Msg("trade", "hub", "submit news/triage",
                    f"{triage.get('scanned') or n_events} 条 → {triage.get('batches') or 1} 批"
                    f"（{triage.get('batch_minutes') or 5} 分钟/批）", "request"),
                Msg("hub", "news", "重要性评估",
                    f"打分 0-10；阈值 {triage.get('min_score')}；最多留 {triage.get('limit')} 条",
                    "request"),
                Msg("news", "hub", "重要新闻清单",
                    f"保留 {len(triage.get('kept') or [])} / 丢弃 {triage.get('dropped')}"
                    + ("（模型不可用，按上游分值兜底）" if triage.get("degraded") else ""),
                    "return"),
                Msg("hub", "trade", "triage result", "kept + why + impact", "return"),
            ]
        if brief_chars:
            msgs += [
                Msg("trade", "handoff", "handoff/pack", "events_digest + 行情 → 送审件", "request"),
                Msg("handoff", "trade", "brief", f"{brief_chars} 字；truncated={brief_truncated}",
                    "return"),
            ]

        routing = debate.get("routing") or {}
        matched = routing.get("matched") or {}
        for i, (lane, short, _, full) in enumerate(seat_lanes, 1):
            item = next((v for v in views if str(v.get("speaker")) == full), {})
            text = str(item.get("text") or "")
            cap = str(item.get("capability") or "")
            n_assigned = int(matched.get(cap) or 0)
            msgs += [
                Msg("trade", "hub", f"分发事件 → {short}",
                    f"按关键词命中 {n_assigned} 条（Coordinator 也知道每人关注什么）",
                    "request"),
                Msg("hub", lane, "brief",
                    f"assigned_events={n_assigned}；只读同一份 evidence", "request"),
                Msg(lane, "hub", "观点", f"{len(text)} 字；立场 {item.get('stance') or '—'}",
                    "return"),
                Msg("hub", "trade", "观点回传", "text", "return"),
            ]

        msgs += [
            Msg("trade", "hub", "未命中事件 → 经理",
                f"{len(routing.get('unmatched') or [])} 条没有对应研究员，直接给经理",
                "request"),
            Msg("trade", "hub", "提交经理汇总", f"{len(views)} 份研究员观点 + 未命中事件",
                "request"),
            Msg("hub", "supervisor", "汇总（经理）", "把观点并成一条可被质询的立场", "request"),
            Msg("supervisor", "trade", "经理立场",
                (summary.splitlines()[0][:40] if summary else "（无）"), "return"),
            Msg("trade", "hub", "提交 Debate", "经理立场 + 同一份证据", "request"),
            Msg("hub", "debate", "派发 panel", f"经理 × 质询方；{rounds} 轮", "request"),
        ]
        loop_caps: Dict[str, str] = {}
        for r in range(1, rounds + 1):
            tag = f"R{r}"
            loop_caps[tag] = f"第 {r} 轮｜经理 × 质询方"
            msgs += [
                Msg("debate", "supervisor", f"陈述 {tag}", "守住立场，给出条件与证伪", "request",
                    loop=tag),
                Msg("supervisor", "debate", f"立场 {tag}", "方向/条件/失效值", "return", loop=tag),
                Msg("debate", "challenger", f"质询 {tag}", "反例、被忽略的证据、假设", "request",
                    loop=tag),
                Msg("challenger", "debate", f"反例 {tag}", "要求回应", "return", loop=tag),
            ]
        msgs += [
            Msg("debate", "hub", "debate result", f"{duel.get('speeches') or 0} 条发言",
                "return"),
            Msg("hub", "trade", "辩论结果", "transcript", "return"),
            Msg("supervisor", "audit", "提交审计/风控",
                "经理立场 + 辩论全文", "request"),
            Msg("audit", "supervisor", "审计结论",
                (str((debate.get("audit") or {}).get("text") or "").splitlines() or ["（无）"])[0][:40],
                "return"),
            Msg("trade", "hub", "提交终裁", "观点 + 辩论 + 审计", "request"),
            Msg("hub", "supervisor", "终裁", "汇总后签发", "request"),
            Msg("supervisor", "trade", "经理终裁", f"decision={decision}", "return"),
            Msg("trade", "hub", "submit report/build",
                f"topic + panel + flow trace（{len(msgs) + 4} 条消息）", "request"),
            Msg("hub", "report", "派发 report/build", "panel + flow trace", "request"),
            Msg("report", "trade", "Markdown 报告",
                (f"{report_chars:,} 字（含消息流程图）" if report_chars
                 else "含消息流程图（本节由 Reporter 生成）"), "return"),
            Msg("trade", "trade", "落盘 + 渲染",
                "trade_report.md / trade_result.json / flow.jpg", "self"),
        ]
        for i, m in enumerate(msgs, start=1):
            m.seq = i
        used = {m.src for m in msgs} | {m.dst for m in msgs}
        actors = [a for a in actors if a[0] in used]
        return cls(title=topic or "多智能体消息传递图",
                   subtitle=f"{date}｜观点模式：{len(views)} 位研究员 → 经理 × 质询方 "
                            f"{rounds} 轮｜裁决 {decision}｜行情 {spot_txt}",
                   actors=actors, messages=msgs,
                   notes=[
                       "每个角色一种颜色：研究员与 Debate 的往返用该席位自己的颜色。",
                       "顺序是硬的：研究员各出观点 → 经理汇总立场 → 经理×质询方多轮 → 经理终裁 → 报告。",
                       "所有 Agent 不点对点直连：注册 / 取任务 / 回结果都走 Hub。",
                   ],
                   meta={"date": date, "sources": src, "events": n_events,
                         "scheduled": n_sched, "calendar": n_cal, "rounds": rounds,
                         "speeches": len(views) + int(duel.get("speeches") or 0),
                         "decision": decision, "participants": len(views),
                         "seats": len(seat_lanes), "flow_mode": "views_then_debate",
                         "loop_caps": loop_caps, "report_chars": report_chars})

    # ---------- 构建 ----------
    @classmethod
    def from_bundle(cls, scan: Dict[str, Any], market: Dict[str, Any],
                    debate: Dict[str, Any], report_chars: int = 0,
                    topic: str = "", brief_chars: int = 0,
                    brief_truncated: bool = False) -> "FlowTrace":
        if str(debate.get("flow_mode") or "") == "views_then_debate":
            return cls._views_trace(scan, market, debate, report_chars, topic,
                                    brief_chars, brief_truncated)
        meta = scan.get("meta") or {}
        src = meta.get("sources") or {}
        n_events = len(scan.get("events") or [])
        n_sched = len(scan.get("scheduled") or [])
        n_cal = len(scan.get("calendar") or [])
        keywords = meta.get("keywords") or []
        date = scan.get("date") or meta.get("date") or ""
        rounds = debate.get("rounds")
        speeches = len(debate.get("transcript") or [])
        decision = debate.get("decision")
        judge_obj = debate.get("judge") or {}
        judge = judge_obj.get("text") or ""
        confidence = judge_obj.get("confidence") or ""
        stopped = debate.get("stopped_reason") or ""
        chars = debate.get("chars_used") or 0
        m = re.search(r"(?:裁决|结论)\s*[】\]]?\s*[:：]?\s*(BULL|BEAR|NEUTRAL)",
                      judge, re.I)
        judge_stance = m.group(1).upper() if m else ""
        judge_label = judge_stance or decision
        spot = market.get("spot") or {}
        spot_txt = "、".join(f"{k}{v.get('chg_pct', 0):+.2f}%"
                            for k, v in list(spot.items())[:4]) or "—"
        src_txt = " / ".join(f"{k} {v}" for k, v in src.items() if v) or "—"

        # 席位名：引擎回包的 participants 为准；缺了从 transcript 取；再退默认 4 席
        names = [str(n) for n in (debate.get("participants") or [])]
        if not names:
            names = list(dict.fromkeys(str(t.get("speaker") or "")
                                       for t in (debate.get("transcript") or [])))
        if not names:
            names = ["正方·政策与基本面", "正方·资金与技术",
                     "反方·估值与盈利", "反方·历史与情绪反证"]
        n_people = len(names)

        # 每个席位一条泳道：Debate 与“每个人”的往返必须各自可见，不能合并成一条
        seat_lanes = []
        for i, full in enumerate(names):
            short, role = _seat_parts(full)
            seat_lanes.append((f"seat{i + 1}", short, f"{short}\n({role})"))

        seat_of = {full: lane for full, (lane, _, _) in zip(names, seat_lanes)}
        short_of = {full: short for full, (_, short, _) in zip(names, seat_lanes)}

        # 场次：配置里几场 debate 就画几条评议器泳道（没配就一场）
        raw_sessions = debate.get("debates") or []
        sessions: List[Dict[str, Any]] = []
        for i, item in enumerate(raw_sessions):
            mem = [str(x) for x in (item.get("seats") or []) if str(x) in seat_of]
            if mem:
                sessions.append({
                    "name": str(item.get("name") or f"Debate#{i + 1}"),
                    "seats": mem,
                    "rounds": int(item.get("rounds") or rounds or 1),
                    "speeches": item.get("speeches"),
                    "decision": item.get("decision"),
                    "judge": str(item.get("judge") or ""),
                })
        if not sessions:
            sessions = [{"name": "Debate", "seats": list(names),
                         "rounds": int(rounds or 1), "speeches": speeches,
                         "decision": decision, "judge": judge}]
        judge_every = bool(debate.get("judge_every_round"))

        debate_lanes: List[Tuple[str, str]] = []
        for i, sess in enumerate(sessions):
            single = len(sessions) == 1
            lane = "debate" if single else f"debate{i + 1}"
            tail = sess["name"].split("·")[-1]
            label = "Debate\n(评议器)" if single else f"Debate{i + 1}\n({tail})"
            sess["lane"] = lane
            debate_lanes.append((lane, label))

        triage = scan.get("triage") or {}
        news_lane = [("news", "News\n(新闻评估)")] if triage else []
        actors = [
            ("trade", "Trade Agent\n/ Coordinator"),
            ("hub", "Hub\n(8787)"),
            ("events", "EventScout\n(事件官)"),
            *news_lane,
            ("sources", "数据源\n(6 源)"),
            ("handoff", "Handoff\n(送审/台账)"),
            *debate_lanes,
            *[(k, lab) for k, _, lab in seat_lanes],
            ("supervisor", "Supervisor\n(经理/终审)"),
            ("report", "Reporter\n(报告)"),
        ]
        has_scan = bool(scan.get("date") or n_events or n_sched or keywords)
        has_brief = bool(brief_chars)

        msgs: List[Msg] = []
        if has_scan:
            msgs += [
                Msg("trade", "hub", "submit events/scan",
                    f"date={date}；keywords={len(keywords)}；horizon=5", "request"),
                Msg("hub", "events", "派发 task",
                    "capability=events / action=scan", "request"),
                Msg("events", "sources", "crawl(keyword, date)",
                    "6 源并行；只收 published=当天", "request"),
                Msg("sources", "events", "原始新闻",
                    f"{src_txt}；合计 {sum(src.values()) if src else '—'} 条", "return"),
                Msg("events", "events", "EventOfficer",
                    "规则 + 事实 → 未来日历（MSCI/PMI/月末）", "self"),
                Msg("events", "hub", "scan result",
                    f"events={n_events}；scheduled={n_sched}；calendar={n_cal}", "return"),
                Msg("hub", "trade", "events result",
                    "digest + calendar + meta.sources", "return"),
            ]
        if triage:
            kept_n = len(triage.get("kept") or [])
            msgs += [
                Msg("trade", "hub", "submit news/triage",
                    f"候选 {triage.get('scanned') or n_events} 条 → 只问“哪条对交易重要”",
                    "request"),
                Msg("hub", "news", "重要性评估",
                    f"打分 0-10；阈值 {triage.get('min_score')}；最多留 {triage.get('limit')} 条",
                    "request"),
                Msg("news", "hub", "重要新闻清单",
                    f"保留 {kept_n} 条 / 丢弃 {triage.get('dropped')} 条"
                    + ("（模型未配置，按上游分值兜底）" if triage.get("degraded") else ""),
                    "return"),
                Msg("hub", "trade", "triage result",
                    "kept[{importance, impact, why}] + dropped", "return"),
            ]
        if has_brief:
            msgs += [
                Msg("trade", "handoff", "handoff/pack",
                    "events_digest + 行情 → 送审件", "request"),
                Msg("handoff", "trade", "brief",
                    f"{brief_chars} 字；truncated={brief_truncated}", "return"),
            ]
        rounds = int(rounds or 1)
        # 发言明细：(轮, 席位) → 该条 transcript，图上写字数与立场，不写“若干”
        by_seat: Dict[Tuple[int, str], Dict[str, Any]] = {}
        for t in (debate.get("transcript") or []):
            by_seat.setdefault((int(t.get("round") or 1), str(t.get("speaker") or "")), t)

        loop_caps: Dict[str, str] = {}
        multi = len(sessions) > 1
        for i, sess in enumerate(sessions, 1):
            lane = sess["lane"]
            rds = int(sess["rounds"] or 1)
            n_s = len(sess["seats"])
            msgs += [
                Msg("trade", "hub", "submit debate/run",
                    (f"{sess['name']}｜{n_s} 席 × {rds} 轮" if multi
                     else f"{n_s} 席 × {rds} 轮（每席每轮 1 次）；calendar={n_cal}"),
                    "request"),
                Msg("hub", lane, "派发 panel",
                    "participants / judge / context.evidence", "request"),
            ]
            # 每一轮都完整画：Debate 逐席派题 → 逐席回言（可多场并排）
            for r in range(1, rds + 1):
                tag = f"S{i}R{r}" if multi else f"R{r}"
                loop_caps[tag] = (f"第 {r} 轮｜{sess['name']}" if multi
                                  else f"第 {r} 轮")
                for full in sess["seats"]:
                    k = seat_of[full]
                    short = short_of[full]
                    item = by_seat.get((r, full)) or {}
                    txt = str(item.get("text") or "")
                    stance = item.get("stance") or "—"
                    msgs += [
                        Msg(lane, k, f"派题 {tag[-2:]}",
                            f"{short}：景气/订单/政策边际（第 {r}/{rds} 轮）",
                            "request", loop=tag),
                        Msg(k, lane, f"发言 {tag[-2:]}",
                            f"{len(txt)} 字；立场 {stance}（第 {r}/{rds} 轮）",
                            "return", loop=tag),
                    ]
                if judge_every:
                    msgs += [
                        Msg(lane, "supervisor", f"复核 {tag[-2:]}",
                            f"{n_s} 席发完 → 第 {r}/{rds} 轮复核",
                            "request", loop=tag),
                        Msg("supervisor", lane, f"裁决 {tag[-2:]}",
                            "verdict + critique" if r < rds else "签发 verdict",
                            "return", loop=tag),
                    ]
            msgs += [
                Msg(lane, "hub", "panel result",
                    f"{sess.get('speeches') or 0} 条发言；decision={sess.get('decision')}",
                    "return"),
                Msg("hub", "trade", "debate result",
                    "transcript + 决策", "return"),
            ]

        # 讨论完 → 向经理（Supervisor）汇报 → 经理汇总 → 再出报告
        msgs += [
            Msg("trade", "hub", "提交经理汇总",
                f"{len(sessions)} 场 debate 的发言合并", "request"),
            Msg("hub", "supervisor", "汇总（经理）",
                f"合并 {len(sessions)} 场 × 各席位 → 一份汇报", "request"),
            Msg("supervisor", "trade", "经理汇总裁决",
                f"decision={decision}；{speeches} 条发言", "return"),
            Msg("trade", "hub", "submit report/build",
                f"topic + panel + flow trace（{len(msgs) + 4} 条消息）", "request"),
            Msg("hub", "report", "派发 report/build",
                "panel result + flow trace（消息图交给报告）", "request"),
            Msg("report", "trade", "Markdown 报告",
                (f"{report_chars:,} 字（含消息流程图）" if report_chars
                 else "含消息流程图（本节由 Reporter 生成）"), "return"),
            Msg("trade", "trade", "落盘 + 渲染",
                "trade_report.md / trade_result.json / flow.jpg", "self"),
        ]
        for i, m in enumerate(msgs, start=1):
            m.seq = i
        # 只保留真正出现在消息里的角色，避免画一排空泳道
        used = {m.src for m in msgs} | {m.dst for m in msgs}
        actors = [a for a in actors if a[0] in used]
        head = f"{date}｜" if date else ""
        return cls(
            title=topic or "多智能体消息传递图",
            subtitle=f"{head}{n_people} 席 × {rounds} 轮｜{speeches} 条发言｜"
                     f"裁决 {judge_label}｜行情 {spot_txt}",
            actors=actors, messages=msgs,
            notes=[
                "所有 Agent 不点对点直连：注册 / 取任务 / 回结果都走 Hub（HTTP+长轮询）。",
                "每个角色一种颜色，席位与 Debate 的那对往返用该席位自己的颜色。",
                "本 panel 的收口是 Supervisor；风控官与双审计在子图 B（trade 项目已有，panel 未启用）。",
            ],
            meta={"date": date, "sources": src, "events": n_events,
                  "scheduled": n_sched, "calendar": n_cal,
                  "rounds": rounds, "speeches": speeches,
                  "decision": decision, "chars": chars,
                  "participants": n_people, "has_scan": has_scan,
                  "has_brief": has_brief, "seats": len(seat_lanes),
                  "debates": len(sessions), "judge_every": judge_every,
                  "loop_caps": loop_caps,
                  "report_chars": report_chars},
        )

    @classmethod
    def from_run_dir(cls, run_dir: str | Path) -> "FlowTrace":
        d = Path(run_dir)
        bundle = json.loads((d / "trade_result.json").read_text(encoding="utf-8"))
        report = d / "trade_report.md"
        chars = len(report.read_text(encoding="utf-8")) if report.exists() else 0
        sup = bundle.get("handoff") or {}
        brief = sup.get("payload") or ""
        subject = ""
        if report.exists():
            for line in report.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("- subject："):
                    subject = line.split("：", 1)[1].strip()
                    break
        return cls.from_bundle(bundle.get("scan") or {}, bundle.get("market") or {},
                               bundle.get("debate") or {}, chars, topic=subject,
                               brief_chars=len(brief),
                               brief_truncated=bool(sup.get("truncated")))

    # ---------- 输出 ----------
    @classmethod
    def from_pipeline_run(cls, run: Dict[str, Any], spec: Dict[str, Any],
                          title: str = "") -> "FlowTrace":
        """通用 pipeline 消息流：Coordinator 派 task、角色回 result。

        角色可以是框架内置 worker，也可以是外部 DSH 角色 subagent；这里只读
        Hub/Coordinator 的步骤事实，因此所有 Project 共用同一套消息图。
        """
        steps_spec = {s.get("name"): s for s in (spec.get("steps") or [])}
        run_steps = run.get("steps") or {}
        actors = [("coordinator", "Coordinator\n(Hub)")]
        for name, step_spec in steps_spec.items():
            label = step_spec.get("capability") or name
            actors.append((name, f"{label}\n({name})"))
        msgs = []
        n = 0
        for name, step_spec in steps_spec.items():
            step = run_steps.get(name) or {}
            n += 1
            msgs.append(Msg("coordinator", name, f"task {name}",
                            f"{step_spec.get('capability') or name}/{step_spec.get('action') or ''}"
                            + (" ← " + ", ".join(step_spec.get("depends_on") or []) if step_spec.get("depends_on") else ""),
                            "request", seq=n))
            n += 1
            result = step.get("result")
            usage = result.get("_hub_usage") if isinstance(result, dict) else None
            detail = str(step.get("state") or "pending")
            if isinstance(usage, dict) and isinstance(usage.get("usage"), dict):
                detail += f"；{usage.get('usage', {}).get('totalTokens', 0)} token"
            msgs.append(Msg(name, "coordinator", f"result {name}", detail, "return", seq=n))
        cost = {}
        try:
            from ..observability.cost import UsageLedger

            ledger = UsageLedger()
            for name, step in run_steps.items():
                result = step.get("result")
                usage = result.get("_hub_usage") if isinstance(result, dict) else None
                if isinstance(usage, dict) and isinstance(usage.get("usage"), dict):
                    ledger.add(usage.get("role") or name, usage["usage"],
                               model=str(usage.get("model") or ""))
            cost = ledger.summary()
        except Exception:
            cost = {}
        pipeline = spec.get("name") or run.get("pipeline") or "pipeline"
        return cls(text := (title or f"消息流 · {pipeline}"),
                   f"{pipeline} · {run.get('run_id') or ''}",
                   actors, msgs, notes=[], meta={"pipeline": pipeline,
                                                 "run_id": run.get("run_id")},
                   cost=cost)

    def render_mermaid(self) -> str:
        """不依赖字体/Pillow 的消息序列图，便于在 Markdown/浏览器中渲染。"""
        lines = ["sequenceDiagram", "    autonumber"]
        for actor_id, label in self.actors:
            short = str(label).replace("\n", " ").replace(":", "：")
            lines.append(f"    participant {actor_id} as {short}")
        for m in self.messages:
            arrow = "-->>" if m.kind == "return" else "->>"
            label = str(m.label).replace("\n", " ").replace(":", "：")
            lines.append(f"    {m.src}{arrow}{m.dst}: {label}")
        return "\n".join(lines) + "\n"

    def save_json(self, path: str | Path) -> None:
        data = {
            "title": self.title, "subtitle": self.subtitle,
            "actors": self.actors,
            "messages": [m.__dict__ for m in self.messages],
            "notes": self.notes, "meta": self.meta, "cost": self.cost,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1),
                             encoding="utf-8")

    def render(self, out_path: str | Path) -> None:
        render_sequence(self, out_path)

    def as_rows(self) -> List[Dict[str, Any]]:
        """给 Reporter 用：一条消息一行，报告里原样列出“谁交给了谁”。"""
        return [{"seq": m.seq, "src": m.src, "dst": m.dst, "label": m.label,
                 "payload": m.payload, "kind": m.kind, "loop": m.loop}
                for m in self.messages]


# ───────────────────────────────────────────── 绘图工具
def _font(size: int):
    if ImageFont is None:
        raise RuntimeError("需要 Pillow 才能画图：pip install pillow")
    return ImageFont.truetype(str(_font_path()), size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont,
          max_w: float) -> List[str]:
    lines, cur = [], ""
    for ch in str(text):
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if draw.textlength(cur + ch, font=f) <= max_w:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines or [""]


def _arrow(draw: ImageDraw.ImageDraw, x1: float, y1: float, x2: float, y2: float,
           color: str, width: int = 2, dashed: bool = False) -> None:
    if dashed:
        total = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        n = max(1, int(total / 10))
        for i in range(n):
            if i % 2:
                continue
            a = i / n
            b = min(1, (i + 1) / n)
            draw.line([(x1 + (x2 - x1) * a, y1 + (y2 - y1) * a),
                       (x1 + (x2 - x1) * b, y1 + (y2 - y1) * b)],
                      fill=color, width=width)
    else:
        draw.line([(x1, y1), (x2, y2)], fill=color, width=width)
    # 箭头三角
    import math
    ang = math.atan2(y2 - y1, x2 - x1)
    size = 11
    p1 = (x2, y2)
    p2 = (x2 - size * math.cos(ang - 0.42), y2 - size * math.sin(ang - 0.42))
    p3 = (x2 - size * math.cos(ang + 0.42), y2 - size * math.sin(ang + 0.42))
    draw.polygon([p1, p2, p3], fill=color)


def _box(draw: ImageDraw.ImageDraw, x: float, y: float, w: float, h: float,
         fill: str, border: str, radius: int = 8) -> None:
    draw.rounded_rectangle([x, y, x + w, y + h], radius=radius,
                           fill=fill, outline=border, width=1)


def _center_text(draw: ImageDraw.ImageDraw, box: Tuple[float, float, float, float],
                 text: str, f: ImageFont.FreeTypeFont, fill: str,
                 line_gap: int = 2) -> None:
    x1, y1, x2, y2 = box
    lines = str(text).split("\n")
    heights = [draw.textbbox((0, 0), ln, font=f)[3] for ln in lines]
    total = sum(heights) + line_gap * (len(lines) - 1)
    y = y1 + (y2 - y1 - total) / 2
    for ln, h in zip(lines, heights):
        w = draw.textlength(ln, font=f)
        draw.text((x1 + (x2 - x1 - w) / 2, y), ln, font=f, fill=fill)
        y += h + line_gap


# ───────────────────────────────────────────── 主渲染
# ───────────────────────────────────────────── 通道标签 / 成本区块
#: 连线通道 → (底色, 字色)。LLM 用暖色，一眼认出"这几条在花钱"。
CHANNEL_COLORS = {
    "LLM": ("#fff7ed", "#c2410c"),
    "TCP": ("#eff6ff", "#1d4ed8"),
    "外网": ("#ecfdf5", "#047857"),
    "本地": ("#f1f5f9", "#475569"),
}
#: 这些角色收到命令后会调模型，它们发回的结果算 LLM 通道
_LLM_ROLES = {"supervisor", "debate", "challenger", "audit", "news"}


def _is_llm_actor(aid: str) -> bool:
    return str(aid).startswith("seat") or str(aid) in _LLM_ROLES


def _channel_of(m: "Msg") -> str:
    """推断一条线走什么通道。

    口径：命令路由 = TCP；worker 把模型结果发回来 = LLM（真正烧 token 的那一段）；
    抓外部数据源 = 外网；同一角色内部（规则/落盘）= 本地。
    这样图上看 LLM 的线段就对应成本表里那一行，不用逐条猜。
    """
    if m.channel:
        return m.channel
    if m.src == m.dst or m.kind == "self":
        return "本地"
    if "sources" in (m.src, m.dst):
        return "外网"
    if m.kind == "return" and _is_llm_actor(m.src):
        return "LLM"
    if m.kind in ("request", "return"):
        return "TCP"
    return "本地"


def _chip_w(d: ImageDraw.ImageDraw, text: str, font: Any) -> float:
    return d.textlength(text, font=font) + 14


def _chip(d: ImageDraw.ImageDraw, x: float, y: float, text: str, font: Any) -> float:
    """画一个小圆角标签，返回宽度。y 是标签顶边。"""
    bg, fg = CHANNEL_COLORS.get(text, ("#f1f5f9", "#475569"))
    w = _chip_w(d, text, font)
    d.rounded_rectangle([x, y, x + w, y + 17], radius=8, fill=bg, outline=fg, width=1)
    d.text((x + 7, y + 1), text, font=font, fill=fg)
    return w


def _channel_legend(d: ImageDraw.ImageDraw, xy: Tuple[float, float], font: Any) -> None:
    """标题下的通道图例：LLM=调模型（花钱）/ TCP=命令路由 / 外网=抓取 / 本地=进程内。"""
    x, y = xy
    d.text((x, y + 1), "连线通道：", font=font, fill=C_SUB)
    x += d.textlength("连线通道：", font=font) + 6
    for name in ("LLM", "TCP", "外网", "本地"):
        x += _chip(d, x, y, name, font) + 8


def _fmt_int(n: Any) -> str:
    try:
        return f"{int(n or 0):,}"
    except (TypeError, ValueError):
        return "—"


def _elide(text: str, font: Any, draw: Any, max_w: float) -> str:
    text = str(text or "")
    if draw.textlength(text, font=font) <= max_w:
        return text
    cut = text
    while cut and draw.textlength(cut + "…", font=font) > max_w:
        cut = cut[:-1]
    return (cut or text[:1]) + "…"


def _cost_panel(d: ImageDraw.ImageDraw, box: Tuple[float, float, float, float],
                cost: Dict[str, Any], f_small: Any, f_tiny: Any) -> None:
    """图底部画「本局花费」：逐模型 token、合计金额、未定价提示。"""
    x1, y1, x2, y2 = box
    w = x2 - x1
    _box(d, x1, y1, w, y2 - y1, "#ffffff", C_BORDER, 12)

    rows = list(cost.get("rows") or [])
    total = float(cost.get("total") or 0.0)
    missing = list(cost.get("missing") or [])
    currency = str(cost.get("currency") or "CNY")
    unit = "¥" if currency == "CNY" else f"{currency} "

    head = (f"本次花费（按模型）：合计 {unit}{total:.4f}"
            + (f" · {int(cost.get('calls') or 0)} 次调用" if cost.get("calls") else ""))
    d.text((x1 + 18, y1 + 14), head, font=f_small, fill=C_TITLE)
    d.text((x1 + 18, y1 + 40),
           "模型 / 用它的环节 / 输入 / 缓存命中 / 输出 / 合计 token / 花费",
           font=f_tiny, fill=C_SUB)

    col = [x1 + 18, x1 + w * 0.30, x1 + w * 0.52, x1 + w * 0.62,
           x1 + w * 0.72, x1 + w * 0.81, x1 + w * 0.91]
    right = x1 + w - 18
    y = y1 + 64
    row_h = 30
    for i, row in enumerate(rows):
        if i % 2 == 0:
            d.rectangle([x1 + 10, y - 3, x2 - 10, y + row_h - 8], fill="#f8fafc")
        model = _elide(str(row.get("model") or "—"), f_tiny, d, w * 0.30 - 12)
        callers = _elide("、".join(row.get("callers") or []) or "—", f_tiny, d, w * 0.22 - 12)
        d.text((col[0], y), model, font=f_tiny, fill=C_TITLE)
        d.text((col[1], y), callers, font=f_tiny, fill=C_SUB)
        d.text((col[2], y), _fmt_int(row.get("prompt")), font=f_tiny, fill=C_TITLE)
        d.text((col[3], y), _fmt_int(row.get("cached")), font=f_tiny, fill=C_SUB)
        d.text((col[4], y), _fmt_int(row.get("completion")), font=f_tiny, fill=C_TITLE)
        d.text((col[5], y), _fmt_int(row.get("total")), font=f_tiny, fill=C_TITLE)
        price_txt = (f"{unit}{float(row.get('cost') or 0):.4f}"
                     if row.get("priced", True) else "未定价")
        tw = d.textlength(price_txt, font=f_tiny)
        d.text((right - tw, y), price_txt, font=f_tiny, fill=C_TITLE)
        y += row_h

    d.line([(col[0], y - 4), (right, y - 4)], fill=C_BORDER, width=1)
    d.text((col[0], y + 2), "合计", font=f_tiny, fill=C_TITLE)
    tokens_total = sum(int(r.get("total") or 0) for r in rows)
    d.text((col[5], y + 2), _fmt_int(tokens_total), font=f_tiny, fill=C_TITLE)
    total_txt = f"{unit}{total:.4f}"
    tw = d.textlength(total_txt, font=f_tiny)
    d.text((right - tw, y + 2), total_txt, font=f_tiny, fill=C_TITLE)

    endpoint = str(cost.get("endpoint") or "")
    providers = [str(p) for p in (cost.get("providers") or []) if p]
    note = "口径：端点回包 usage × config/llm.json 单价（每百万 token）；估算，不含高峰翻倍与重试"
    if len(providers) > 1:
        note += f" · 混用端点 {' + '.join(providers)}（各按自家单价）"
    elif endpoint:
        note += f" · 端点 {endpoint}"
    elif providers:
        # 只知道是哪一家、不知道具体 host（例如端点由别处注入）时，别把 provider 名写成 host
        note += f" · 按 {providers[0]} 价目"
    if missing:
        note += f"；未定价按 0 计：{_elide('、'.join(missing), f_tiny, d, w * 0.4)}"
    d.text((x1 + 18, y + 26), _elide(note, f_tiny, d, right - (x1 + 18)),
           font=f_tiny, fill=C_SUB)


def render_sequence(trace: FlowTrace, out_path: str | Path) -> None:
    if Image is None:
        raise RuntimeError("需要 Pillow 才能画图：pip install pillow")
    actors = trace.actors
    n_actor = len(actors)
    n_msg = len(trace.messages)
    lane_gap = 122 if n_actor >= 11 else (158 if n_actor >= 9 else 196)
    y_start = 300
    step = 30 if n_msg > 40 else (36 if n_msg > 28 else 44)
    y_line1 = y_start + step * max(1, n_msg) + 22
    x0 = 135
    lane_end = x0 + lane_gap * max(0, n_actor - 1)
    list_w, gap_x = 1010, 80
    Wc = int(lane_end + gap_x + list_w + 40)
    sub_h = 340
    cost_rows = list((trace.cost or {}).get("rows") or [])
    cost_h = (96 + 30 * len(cost_rows)) if cost_rows else 0
    Hc = int(y_line1 + 50 + sub_h + (cost_h + 30 if cost_h else 0) + 80)

    img = Image.new("RGB", (Wc, Hc), C_BG)
    d = ImageDraw.Draw(img)
    f_title, f_sub = _font(42), _font(21)
    f_actor = _font(19 if n_actor <= 9 else (16 if n_actor <= 11 else 14))
    f_msg = _font(15 if n_msg <= 30 else 13)
    f_small, f_tiny = _font(14), _font(13)

    # 标题
    d.text((80, 42), trace.title, font=f_title, fill=C_TITLE)
    d.text((82, 102), trace.subtitle, font=f_sub, fill=C_SUB)
    d.text((Wc - 360, 48), datetime.now().strftime("%Y-%m-%d %H:%M"),
           font=f_small, fill=C_SUB)

    # 通道图例：一眼看出哪条线在花钱（LLM）哪条只是命令路由（TCP）
    _channel_legend(d, (82, 132), f_tiny)

    xs = [x0 + lane_gap * i for i in range(n_actor)]
    x_of = {aid: xs[i] for i, (aid, _) in enumerate(actors)}
    # 每个角色一种颜色：席位互不撞色，Debate/Supervisor 各有各的色
    seat_ids = [aid for aid, _ in actors if str(aid).startswith("seat")]
    debate_ids = [aid for aid, _ in actors if str(aid).startswith("debate")]
    color_of = dict(_FIXED_COLORS)
    for i, aid in enumerate(debate_ids):
        color_of[aid] = _DEBATE_COLORS[i % len(_DEBATE_COLORS)]
    for i, aid in enumerate(seat_ids):
        color_of[aid] = _SEAT_COLORS[i % len(_SEAT_COLORS)]
    actor_w = min(168, max(92, lane_gap - 10))
    actor_h = 58
    y_actor, y_line0 = 170, 228

    # 轮次框：每一轮一个框（不填充，免得盖住生命线），框住 Debate→各席→Supervisor
    loop_groups: Dict[str, List[Msg]] = {}
    for m in trace.messages:
        if m.loop:
            loop_groups.setdefault(m.loop, []).append(m)
    n_seats = int(trace.meta.get("seats") or sum(
        1 for aid, _ in actors if str(aid).startswith("seat")))
    caps = trace.meta.get("loop_caps") or {}
    for tag, group in loop_groups.items():
        ys = [y_start + (m.seq - 1) * step for m in group]
        # 轮次框只框住这一轮真正参加的角色（多场 debate 各框各的）
        xs_g = [x_of[m.src] for m in group] + [x_of[m.dst] for m in group]
        gx1, gx2 = min(xs_g) - 56, max(xs_g) + 56
        d.rounded_rectangle([gx1, min(ys) - 20, gx2, max(ys) + 10],
                            radius=10, outline="#bfdbfe", width=2)
        cap = caps.get(tag) or f"第 {tag} 轮"
        cy = min(ys) - 38
        cw = d.textlength(cap, font=f_tiny)
        d.rectangle([gx1 + 4, cy - 2, gx1 + 10 + cw, cy + 16], fill=C_BG)
        d.text((gx1 + 6, cy), cap, font=f_tiny, fill="#1d4ed8")

    # 生命线和角色框
    for i, (aid, label) in enumerate(actors):
        x = xs[i]
        c = color_of.get(aid, C_ACTOR)
        d.line([(x, y_line0), (x, y_line1)], fill=c, width=2)
        _box(d, x - actor_w / 2, y_actor, actor_w, actor_h, c, c, 10)
        _center_text(d, (x - actor_w / 2, y_actor, x + actor_w / 2,
                         y_actor + actor_h), label, f_actor, "#ffffff")

    # 消息
    for m in trace.messages:
        y = y_start + (m.seq - 1) * step
        if y > y_line1 - 16:
            break
        if m.kind == "self" or m.src == m.dst:
            color = C_SELF
        elif m.loop and (m.src in seat_ids or m.dst in seat_ids):
            # 席位 ↔ Debate：用该席位自己的颜色，谁在跟 Debate 说话一目了然
            color = color_of[m.src if m.src in seat_ids else m.dst]
        elif m.loop:
            color = color_of.get("supervisor", C_REQ)
        else:
            color = {"request": C_REQ, "return": C_RET,
                     "note": C_NOTE}.get(m.kind, C_REQ)
        sx, tx = x_of[m.src], x_of[m.dst]
        if m.kind == "self" or m.src == m.dst:
            loop = 30
            d.line([(sx, y), (sx + loop, y)], fill=color, width=2)
            d.line([(sx + loop, y), (sx + loop, y + 14)], fill=color, width=2)
            d.line([(sx + loop, y + 14), (sx + 4, y + 14)], fill=color, width=2)
            _arrow(d, sx + 4, y + 14, sx, y + 14, color, 2)
            lines = _wrap(d, f"{m.seq}. {m.label}", f_msg, 190)
            d.text((sx + loop + 6, y - 15), lines[0], font=f_msg, fill=color)
        else:
            _arrow(d, sx, y, tx, y, color, 2)
            d.ellipse([sx - 8, y - 8, sx + 8, y + 8], fill=color)
            d.text((sx - 5 if m.seq < 10 else sx - 7, y - 6), str(m.seq),
                   font=f_tiny, fill="#ffffff")
            # 通道标签贴在线的下端、线的下方：上方的 label 已经占了 y-18，不抢位
            ch = _channel_of(m)
            if tx > sx:
                _chip(d, tx - 4 - _chip_w(d, ch, f_tiny), y + 7, ch, f_tiny)
            else:
                _chip(d, tx + 4, y + 7, ch, f_tiny)
            # 辩论段（Debate ⇄ 席位/ Supervisor）的标签一律贴 Debate 一侧，
            # 集中在同一列；居中会被 6 条泳道切成互相压字
            if m.loop and ("debate" in (m.src, m.dst)):
                lines = _wrap(d, m.label, f_msg, 108)
                if m.src == "debate":
                    d.text((sx + 9, y - 18), lines[0], font=f_msg, fill=color)
                else:
                    w = d.textlength(lines[0], font=f_msg)
                    d.text((tx - 9 - w, y - 18), lines[0], font=f_msg, fill=color)
            else:
                maxw = max(150, abs(tx - sx) - 24)
                lines = _wrap(d, m.label, f_msg, min(maxw, 320))
                cx = (sx + tx) / 2
                d.text((cx - d.textlength(lines[0], font=f_msg) / 2, y - 18),
                       lines[0], font=f_msg, fill=color)

    # 图例 / 消息清单
    tx0, ty0 = int(lane_end + gap_x), 165
    tx1, ty1 = Wc - 40, y_line1
    _box(d, tx0, ty0, tx1 - tx0, ty1 - ty0, "#ffffff", C_BORDER, 10)
    d.text((tx0 + 18, ty0 + 14), "消息清单（传递内容）", font=_font(20), fill=C_TITLE)
    d.text((tx0 + 18, ty0 + 46), "seq  从 → 到 / 载荷摘要", font=f_tiny, fill=C_SUB)
    y = ty0 + 76
    row_h = min(45, max(24, (ty1 - 10 - y) // max(1, n_msg)))
    short = {"trade": "TA", "hub": "Hub", "events": "ES", "sources": "源",
             "handoff": "HO", "debate": "Debate", "supervisor": "Sup",
             "report": "Rep"}
    for j, (aid, label) in enumerate(actors):
        short.setdefault(aid, str(label).split("\n")[0])
    for m in trace.messages:
        if y + row_h > ty1 - 10:
            break
        bg = "#f8fafc" if m.seq % 2 else "#ffffff"
        d.rectangle([tx0 + 10, y, tx1 - 10, y + row_h - 2], fill=bg)
        d.text((tx0 + 16, y + 6), f"{m.seq:02d}", font=f_tiny, fill=m_color(m.kind))
        d.text((tx0 + 48, y + 6),
               f"{short.get(m.src, m.src)} → {short.get(m.dst, m.dst)}",
               font=f_tiny, fill=C_TITLE)
        lines = _wrap(d, m.payload or m.label, f_tiny, tx1 - tx0 - 70)
        keep = 2 if row_h >= 40 else 1
        base = y + (23 if row_h >= 40 else 18)
        for i, ln in enumerate(lines[:keep]):
            d.text((tx0 + 48, base + i * 15), ln, font=f_tiny, fill=C_SUB)
        y += row_h

    # 底部子图 A：Agent 间通讯
    _subgraph_agent_hub(d, (80, y_line1 + 50, int(Wc * 0.5) - 40,
                            y_line1 + 50 + sub_h), f_small, f_tiny)
    # 底部子图 B：风控/双审计
    _subgraph_risk_audit(d, (int(Wc * 0.5) - 10, y_line1 + 50, Wc - 60,
                             y_line1 + 50 + sub_h), f_small, f_tiny)

    # 底部成本区块：本局花了多少、每个模型各烧了多少 token
    y_cost = y_line1 + 50 + sub_h + 16
    if cost_rows:
        _cost_panel(d, (80, y_cost, Wc - 60, y_cost + cost_h), trace.cost, f_small, f_tiny)

    # 注释
    yy = (y_cost + cost_h + 20) if cost_rows else (y_line1 + 50 + sub_h + 20)
    for note in trace.notes:
        d.text((82, yy), "· " + note, font=f_tiny, fill=C_SUB)
        yy += 18

    img.save(out_path, "JPEG", quality=92)


def m_color(kind: str) -> str:
    return {"request": C_REQ, "return": C_RET, "self": C_SELF,
            "note": C_NOTE}.get(kind, C_REQ)


def _subgraph_agent_hub(d: ImageDraw.ImageDraw, box: Tuple[float, float, float, float],
                        f: ImageFont.FreeTypeFont, ft: ImageFont.FreeTypeFont) -> None:
    x1, y1, x2, y2 = box
    _box(d, x1, y1, x2 - x1, y2 - y1, C_BOX, C_BORDER, 12)
    d.text((x1 + 18, y1 + 12), "子图 A｜Agent 间通讯：全部经 Hub，无点对点", font=f, fill=C_TITLE)
    # 三个框
    cy = y1 + 100
    bw, bh = 190, 56
    ax, hx, bx = x1 + 110, x1 + 470, x1 + 830
    for cx, label in ((ax, "Agent A\n(worker)"), (hx, "Hub\n(任务队列)"),
                      (bx, "Agent B\n(worker)")):
        _box(d, cx - bw / 2, cy, bw, bh, "#ffffff", C_ACTOR, 10)
        _center_text(d, (cx - bw / 2, cy, cx + bw / 2, cy + bh), label, ft, C_ACTOR)
    _arrow(d, ax + bw / 2, cy + 18, hx - bw / 2, cy + 18, C_REQ, 2)
    d.text((ax + 105, cy - 2), "register / poll / submit", font=ft, fill=C_REQ)
    _arrow(d, hx + bw / 2, cy + 38, bx - bw / 2, cy + 38, C_RET, 2)
    d.text((hx + 105, cy + 18), "task(capability,action)", font=ft, fill=C_RET)
    # 禁止直连
    d.line([(ax, cy + bh + 40), (bx, cy + bh + 40)], fill="#dc2626", width=2)
    d.text(((ax + bx) / 2 - 70, cy + bh + 46), "✕ 无直连（禁止 P2P）", font=ft, fill="#dc2626")


def _subgraph_risk_audit(d: ImageDraw.ImageDraw, box: Tuple[float, float, float, float],
                         f: ImageFont.FreeTypeFont, ft: ImageFont.FreeTypeFont) -> None:
    x1, y1, x2, y2 = box
    _box(d, x1, y1, x2 - x1, y2 - y1, C_BOX, C_BORDER, 12)
    d.text((x1 + 18, y1 + 12), "子图 B｜风控官与双审计（trade 项目已有；panel 未启用）",
           font=f, fill=C_TITLE)
    cy = y1 + 92
    bw, bh = 160, 54
    xs = [x1 + 120, x1 + 400, x1 + 680, x1 + 960]
    labels = ["采集 B\n(events)", "审计 A\n(过程复核)", "审计 B\n(终审 J)",
              "报告\n(report)"]
    for cx, label in zip(xs, labels):
        _box(d, cx - bw / 2, cy, bw, bh, "#ffffff", C_ACTOR, 10)
        _center_text(d, (cx - bw / 2, cy, cx + bw / 2, cy + bh), label, ft, C_ACTOR)
    def _mid_label(xa, xb, yy, text, color):
        w = d.textlength(text, font=ft)
        d.text(((xa + xb) / 2 - w / 2, yy), text, font=ft, fill=color)
    # 采集 ⇄ 审计 A
    _arrow(d, xs[0] + bw / 2, cy + 16, xs[1] - bw / 2, cy + 16, C_REQ, 2)
    _arrow(d, xs[1] - bw / 2, cy + 40, xs[0] + bw / 2, cy + 40, C_RET, 2)
    _mid_label(xs[0] + bw / 2, xs[1] - bw / 2, cy - 18, "draft", C_REQ)
    _mid_label(xs[0] + bw / 2, xs[1] - bw / 2, cy + 44, "review", C_RET)
    # 审计 A → 审计 B
    _arrow(d, xs[1] + bw / 2, cy + 16, xs[2] - bw / 2, cy + 16, C_REQ, 2)
    _mid_label(xs[1] + bw / 2, xs[2] - bw / 2, cy - 18, "audit verdict", C_REQ)
    # 审计 B → 报告
    _arrow(d, xs[2] + bw / 2, cy + 16, xs[3] - bw / 2, cy + 16, C_RET, 2)
    _mid_label(xs[2] + bw / 2, xs[3] - bw / 2, cy - 18, "final ok/block", C_RET)
    # 报告 ⇢ 审计 A（虚线回传）
    _arrow(d, xs[3], cy + bh, xs[1], cy + bh + 34, "#94a3b8", 2, dashed=True)
    d.text(((xs[1] + xs[3]) / 2 - 50, cy + bh + 40), "report for audit",
           font=ft, fill="#64748b")
    # 风控官在审计 A 下方，向上提交 risk brief
    rx, ry = xs[1], cy + 128
    _box(d, rx - bw / 2, ry, bw, bh, "#fffbeb", C_NOTE, 10)
    _center_text(d, (rx - bw / 2, ry, rx + bw / 2, ry + bh), "风控官\n(risk/brief)",
                 ft, "#b45309")
    _arrow(d, rx, ry, rx, cy + bh + 4, C_NOTE, 2)
    d.text((rx + 8, ry - 18), "risk brief", font=ft, fill=C_NOTE)


# ───────────────────────────────────────────── CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="消息流序列图：从一次运行回放 JPG")
    ap.add_argument("--run-dir", required=True, help="含 trade_result.json 的目录")
    ap.add_argument("--out", default=None, help="输出 JPG（默认 <run-dir>/flow.jpg）")
    args = ap.parse_args(argv)
    trace = FlowTrace.from_run_dir(args.run_dir)
    out = Path(args.out) if args.out else Path(args.run_dir) / "flow.jpg"
    trace.save_json(Path(args.run_dir) / "flow_trace.json")
    trace.render(out)
    print(f"已生成 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
