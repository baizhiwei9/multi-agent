"""正反辩论（detective_panel）：框架内检索 → 两正两反 → 限轮辩论 → 收口裁决。

为什么是 4 席 3 轮
------------------
多席位不等于好结论，且 token 成本随轮数**平方级**增长（每轮每个人都要重读全部历史）。
默认最小可用组合：

    正方（提"该做"）  政策与基本面 bull_policy / 资金与技术 bull_flow
    反方（提"不该做"）估值与盈利 bear_valuation / 历史与情绪反证 bear_memory

    默认 4 位分析师（`config/detective_panel.json` 的 `analysts` 条数），每人各出一份观点；
    辩手库仍保留，`with_debaters=True` 时再加 4 位（只适合逐席调用，不整包提交给 debate/run）。

检索在框架内：关键词进，事件出
------------------------------
`multi_agent/frameworks/news/` 已有采集框架（`NewsWatchFramework` + `KeywordSet`），
但它只做**关键词命中过滤与分流**，取数必须注入。所以 `news/collect` 按四级取数：

    1. Hub 上的 `search/<action>` 能力（`mcp-agent` 或 `run_once --search-mcp` 挂载）
    2. 取数命令 `NEWS_FETCH_CMD` / 参数 `cmd`：命令 stdout 输出 JSON（数组或
       {"items":[...]}），字段 `title` + `summary`/`text` + `source` + `published`/
       `published_at` + `url`。这样私有数据源不必进公开仓，运行时挂就行。
    3. `NEWS_FEED_FILE` 指向的新闻池 JSON（离线/回放）
    4. 调用方粘贴正文 `--news`（退路）

关键词由调用方给（逗号/顿号/分号/空格分隔），命中、去重、拼摘要都在框架内完成；
四级都拿不到就返回 `degraded` + 具体原因，**不编造新闻**。

模型档位（默认全 DeepSeek，只有反方用思考模式）
   detective_fast  deepseek-chat       正方两席
   detective_deep  deepseek-reasoner   反方两席（挑毛病需多想一步）
   judge_pro       deepseek-reasoner   裁决官（只跑一次，收口）

**档位可由调用方覆盖**：`context.models = {"bull_policy": "judge_pro"}` 按 capability 生效。

三条硬规矩
----------
1. 所有席位只读同一份 `evidence`，不许自己找数——不统一证据，四个 Agent 会各编一套。
2. 未配模型端点时不许假装跑过：发言带 `【模拟·未配模型】`，报告标"结论不作数"。
3. 上限由 `config/limits.json` 的 `debate` 段控制（participants 6 / speeches 24 /
   rounds 10）；默认 4 位分析师 × 3 轮 = 12 条，仍在 24 条硬闸内。

引擎口径（别写错，否则立场恒为 None、裁决恒为 MODIFY）
   BULL → stance 看多, decision APPROVE
   BEAR → stance 看空, decision REJECT
   NEUTRAL → 不表态, decision MODIFY
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from multi_agent.frameworks.events.scout import EventScout
from multi_agent.frameworks.keywords import (KeywordSet, is_same_day, item_time,
                                             published_day, today_str)
from multi_agent.integrations import llm as llm_layer
from multi_agent.integrations import debate as debate_layer
from multi_agent.integrations.supervisor import ledger as supervisor_ledger
from multi_agent.integrations.supervisor import pack as supervisor_pack
from multi_agent.projects import REGISTRY, Project, RoleSpec
from multi_agent.projects.reporter import MarkdownReporter, Reporter

from examples.detective_panel.panel_config import (analyst_specs, kb_cfg, kb_dir,
                                                   kb_dirs_for, load_config,
                                                   skill_specs_for)
from examples.detective_panel import kb_guard
from examples.detective_panel import evidence
from examples.detective_panel import skill_bind
from examples.detective_panel import roundtable

# ───────────────────────────────────────────── 1. 四个席位（两正两反）
DETECTIVES: List[Dict[str, Any]] = [
    {
        "capability": "bull_policy", "action": "argue", "name": "正方·政策与基本面",
        "profile": "debate",
        "side": "BULL",
        "focus": "从政策与基本面找支持理由：增量措辞、量化目标、盈利与估值匹配",
        "checklist": ["政策原文有没有上一次没提过的新提法",
                      "有没有可核对的量化目标（金额/比例/时限）",
                      "当前估值与盈利是否支持向上",
                      "落地主体是谁、什么时候见效"],
    },
    {
        "capability": "bull_flow", "action": "argue", "name": "正方·资金与技术",
        "profile": "debate",
        "side": "BULL",
        "focus": "从资金与技术找支持理由：增量资金、均线结构、量能配合",
        "checklist": ["消息次日资金是否与表态方向一致（北向/两融/ETF 申赎）",
                      "指数相对 MA40 的位置与斜率",
                      "是否离开最近中枢、有无回抽确认",
                      "量能是温和放大还是缩量反抽"],
    },
    {
        "capability": "bear_valuation", "action": "argue", "name": "反方·估值与盈利",
        "profile": "debate",
        "side": "BEAR",
        "focus": "从估值与盈利挑问题：分位、拥挤度、盈利下修、政策底≠市场底",
        "checklist": ["当前估值分位与拥挤度是否已透支",
                      "盈利预期是上修还是下修",
                      "历史上同类政策后市场平均多久才见底",
                      "哪些证据一旦出现就说明这次又是脉冲"],
    },
    {
        "capability": "bear_memory", "action": "argue", "name": "反方·历史与情绪反证",
        "profile": "debate",
        "side": "BEAR",
        "focus": "用历史类比与情绪指标反证：涨停炸板、成交额脉冲、情绪退潮节奏",
        "checklist": ["之前几次同类会议后的 5/10/20 日走势",
                      "涨停家数与炸板率是否只是脉冲",
                      "成交额放大是否可持续",
                      "期权 PCR / 偏斜是否已转向乐观（乐观即拥挤）"],
    },
]


def _analyst_seat(spec: Dict[str, str]) -> Dict[str, Any]:
    """配置里的一条 → 一个分析师席位（capability 就是配置里的 id）。"""
    sector = spec.get("sector") or spec.get("name") or spec["id"]
    return {"capability": spec["id"], "action": "brief", "kb": spec.get("kb") or "",
            "name": f"分析师·{spec.get('name') or spec['id']}",
            "profile": "detective_deep", "side": "ANALYST",
            "focus": f"{sector}行业分析师：景气、订单与库存、价格与产能、政策边际与估值位置；"
                     "与 Supervisor 注册在同一 worker（同一 agent 进程）",
            "checklist": [f"{sector}板块近 20 日相对上证/沪深300 的强弱（sectors 字段）",
                          "订单/稼动率/库存周期有什么边际变化",
                          "政策、出口管制、集采等对供需的边际影响",
                          "当前估值位置与盈利预期，哪个更可能先动"]}


#: 分析师席位按配置生成：analysts 有几条就有几个 Worker（插在辩手中间）
DETECTIVES[2:2] = [_analyst_seat(spec) for spec in analyst_specs()]

#: 经理（Supervisor）作为**辩手**出场：把研究员的观点汇总成一个可被质询的立场
MANAGER: Dict[str, Any] = {
    "capability": "supervisor", "action": "argue", "name": "经理（Supervisor）",
    "profile": "detective_deep", "side": "BULL",
    "focus": "把各研究员的观点汇总成一条可执行判断（方向/条件/证伪），并对质询当场回应",
    "checklist": ["各研究员的观点哪些互相矛盾，你采信哪条、为什么",
                  "这条判断的成立条件与失效阈值写清楚",
                  "对质询方提出的反例，逐条接受或反驳（指名到证据）"],
}

#: Debate 的质询方（红队）：专挑经理判断里的漏洞，不给面子也不编证据
CHALLENGER: Dict[str, Any] = {
    "capability": "challenger", "action": "argue", "name": "Debate·质询方",
    "profile": "debate", "side": "BEAR",
    "focus": "对经理汇总后的判断做红队质询：反例、被忽略的证据、失效条件",
    "checklist": ["经理的判断里哪一步是“假设”而不是“证据”",
                  "有没有反例/反向证据被漏掉",
                  "如果判断错了，最早会在什么数据上暴露",
                  "每条质疑必须指名到可核对的事实（字段=数值+日期）；只表态不举证的质疑视为无效"],
}

#: 审计/风控：辩论后独立复核经理结论（像 error report：只挑毛病，不替经理拍板）
AUDIT: Dict[str, Any] = {
    "capability": "audit", "action": "review", "name": "审计/风控",
    "profile": "judge_pro",
}

#: 验证官：**不投票**，只把各席的证伪条件排成「什么时候、看什么、什么阈值」。
#: 单独一步、不进 participants——进了辩论席它会被迫表态，排期就变成预测了。
VERIFIER: Dict[str, Any] = {
    "capability": "verifier", "action": "verify", "name": "验证官",
}

#: 事件研究官：**不投票**，只算「事件发生后，各篮子分别怎么走、超额多少」。
#: 价格与篮子由调用方注入（DataHub / CSV），本角色不取数、不联网；
#: 结论是算出来的，模型开关关着也不影响（见 frameworks/event_study.py）。
EVENT_STUDY: Dict[str, Any] = {
    "capability": "event_study", "action": "study", "name": "事件研究官",
}

#: 情景合成官：**不投票**，只把「互斥情形 × 概率 × 读法权重」合成成一张权重表。
#: 它替代的是「拍一个权重」——合成、敏感性、起点对比都是算术（见 frameworks/scenario.py）。
SCENARIO: Dict[str, Any] = {
    "capability": "scenario", "action": "compose", "name": "情景合成官",
}

#: Supervisor（经理/终审）：每轮复核 + 最后收口；profile 仍叫 judge_pro（模型档位）
JUDGE: Dict[str, Any] = {
    "capability": "supervisor", "action": "verdict", "name": "Supervisor（经理/终审）",
    "profile": "judge_pro",
}

#: 检索官：把关键词交给框架内的取数能力
NEWS_CAP, NEWS_ACTION = "news", "collect"
TRIAGE_ACTION = "triage"

#: 报告官（零 token，纯拼装）
REPORT_CAP, REPORT_ACTION = "report", "build"

SIM_TAG = "【模拟·未配模型】"

#: 所有角色共用的 system：必须完全一致，否则服务端前缀缓存命中不了。
#: 角色身份与任务写在用户提示词的“共享前缀之后”，不要写回这里。
PANEL_SYSTEM = ("你是多席评议团的一员，只使用提示词里给出的证据，不许自己找数、不许编数字；"
                "证据缺什么就写缺什么。结论必须能被证伪：写清成立条件与失效阈值。"
                "不寒暄、不复述证据全文。")

STANCE_TO_ENGINE = {"BULL": "看多", "BEAR": "看空"}
VERDICT_TO_ENGINE = {"BULL": "APPROVE", "BEAR": "REJECT", "NEUTRAL": "MODIFY"}
DECISION_TO_READABLE = {"APPROVE": "BULL（看多）", "REJECT": "BEAR（看空）",
                        "MODIFY": "NEUTRAL（不表态）"}
STANCE_TO_READABLE = {"APPROVE": "看多", "REJECT": "看空", "MODIFY": "不表态"}

_STANCE_RE = re.compile(
    r"(?:立场|裁决|结论)\s*[】\]]?\s*[:：]?\s*(BULL|BEAR|NEUTRAL)", re.I)
_CONF_RE = re.compile(r"置信度\s*[:：]\s*([0-9]*\.?[0-9]+)")


def _pick_stance(text: str) -> str:
    """从模型回包里取立场；取不到就 NEUTRAL（不猜）。"""
    m = _STANCE_RE.search(text or "")
    return m.group(1).upper() if m else "NEUTRAL"


# ───────────────────────────────────────────── 2. 证据包 → 文本
def _fmt(value: Any, suffix: str = "", signed: bool = False) -> Optional[str]:
    """安全格式化：不是数字就返回 None（宁可少一行，也不写 'nan'）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return f"{num:+.2f}{suffix}" if signed else f"{num:g}{suffix}"


def _compact_market(market: Dict[str, Any]) -> List[str]:
    """把行情压成「一个指数一行」：13 次调用每次都要重读，字段越少越省。"""
    spot = market.get("spot") or {}
    hist = market.get("history") or {}
    names: List[str] = []
    for pool in (spot, hist):
        for name in pool:
            if name not in names:
                names.append(name)

    lines: List[str] = []
    for name in names:
        s = spot.get(name) or {}
        h = hist.get(name) or {}
        seg: List[str] = []
        for key, label, signed in (("close", "收 ", False), ("chg_pct", "", True),
                                   ("amount_yi", " 亿", False)):
            val = _fmt(s.get(key), "%" if key == "chg_pct" else "", signed)
            if val is not None:
                seg.append(f"{label}{val}")
        ma_val = _fmt(h.get("ma40"))
        if ma_val is not None:
            dev = _fmt(h.get("dev_ma40_pct"), "%", True)
            pos = "上方" if h.get("above_ma40") else "下方"
            seg.append(f"MA40 {ma_val}（{pos}{dev or '—'}）")
        for key, label in (("ret5", "近5日"), ("ret20", "近20日")):
            val = _fmt(h.get(key), "%", True)
            if val is not None:
                seg.append(f"{label} {val}")
        lines.append(f"- market.{name}：" + ("，".join(seg) if seg else "待补"))
    if market.get("as_of"):
        lines.append(f"- market.as_of：{market['as_of']}")
    return lines


def _compact_calendar(cal: Any) -> List[str]:
    """事件日历压成「一天一行」：日期 + 事件 + 备注。

    认得三种输入：字符串（直接贴）、列表（dict 带 date/event/note，或纯字符串）、
    字典（{日期: 事件}）。没有日历就返回空，绝不按记忆补日期。
    """
    if isinstance(cal, str):
        return [f"- calendar：{cal.strip()}"] if cal.strip() else []
    if isinstance(cal, dict):
        cal = [{"date": k, "event": v} for k, v in cal.items()]
    if not isinstance(cal, (list, tuple)):
        return []

    lines: List[str] = []
    for item in list(cal)[:12]:
        if isinstance(item, dict):
            date = str(item.get("date") or item.get("day") or "").strip()
            event = str(item.get("event") or item.get("name") or item.get("text") or "").strip()
            note = str(item.get("note") or item.get("impact") or "").strip()
            if not event:
                continue
            seg = f"- calendar.{date}：{event}" if date else f"- calendar：{event}"
            if note:
                seg += f"（{note}）"
            lines.append(seg)
        elif str(item).strip():
            lines.append(f"- calendar：{str(item).strip()}")
    return lines


def evidence_text(evidence: Optional[Dict[str, Any]]) -> str:
    """把证据包压成模型可读的清单；空值显式写「待补」，不静默省略。"""
    if not evidence:
        return "（证据包为空：所有字段均待补，本轮任何结论都不成立）"
    ev = dict(evidence)
    lines: List[str] = []

    calendar = ev.pop("calendar", None)
    if calendar:
        lines.extend(_compact_calendar(calendar))
    market = ev.pop("market", None)
    if isinstance(market, dict) and market:
        lines.extend(_compact_market(market))

    def _walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                _walk(value, f"{prefix}.{key}" if prefix else str(key))
        elif isinstance(node, (list, tuple)):
            head = "、".join(str(v) for v in node[:6]) or "（空）"
            lines.append(f"- {prefix}：{head}")
        else:
            shown = "待补" if node in (None, "", []) else node
            lines.append(f"- {prefix}：{shown}")

    _walk(ev, "")
    return "\n".join(lines)


def _profile_for(person: Dict[str, Any], params: Dict[str, Any]) -> str:
    """模型档位：调用方 `models` 覆盖 > 席位默认 profile（精确匹配，写错退回默认）。"""
    override = params.get("models")
    if isinstance(override, dict):
        hit = override.get(person["capability"])
        if isinstance(hit, str) and hit.strip():
            return hit.strip()
    return str(person.get("profile") or "chat")


def _ask_llm(profile: str, system: str, prompt: str) -> Dict[str, Any]:
    """一次问答；返回 `llm.chat` 原始结果（失败时 `degraded=True`，不抛异常）。"""
    return llm_layer.chat({"profile": profile, "system": system, "prompt": prompt})


# ───────────────────────────────────────────── 3. 席位发言
_KB_CJK_RE = re.compile(r"[\u4e00-\u9fa5]{2,}")
_KB_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{1,}")


def _kb_chunks(base: Path, chunk_chars: int) -> List[Dict[str, Any]]:
    """把目录里的 .md/.txt 切成小块，每块带来源（文件名#段号）。"""
    chunks: List[Dict[str, Any]] = []
    if not base.exists() or not base.is_dir():
        return chunks
    files = sorted(x for x in base.rglob("*")
                   if x.is_file() and x.suffix.lower() in {".md", ".markdown", ".txt"})
    for f in files:
        try:
            text = kb_guard.read_text(f)      # 共享读锁：别人正在写也不会读到半截
        except kb_guard.GuardError:
            continue
        paras = [x.strip() for x in re.split(r"\n\s*\n", text) if x.strip()]
        buf, idx = "", 1
        for i, para in enumerate(paras, 1):
            para = para[:chunk_chars]
            if buf and len(buf) + len(para) + 1 > chunk_chars:
                chunks.append({"text": buf, "source": f"{f.name}#{idx}"})
                buf, idx = para, i
            else:
                buf = f"{buf}\n{para}".strip()
        if buf:
            chunks.append({"text": buf, "source": f"{f.name}#{idx}"})
    return chunks


def _kb_terms(query: str) -> List[str]:
    """查询词：中文按 2 字以上片段 + 两字切片，英文按单词；去重保序。"""
    found = [m.group(0) for m in _KB_CJK_RE.finditer(query or "")]
    found += [m.group(0).lower() for m in _KB_WORD_RE.finditer(query or "")]
    out: List[str] = []
    for term in found:
        out.append(term)
        if len(term) > 2 and re.fullmatch(r"[\u4e00-\u9fa5]+", term):
            out.extend(term[i:i + 2] for i in range(len(term) - 1))
    seen, uniq = set(), []
    for term in out:
        if term and term not in seen:
            seen.add(term)
            uniq.append(term)
    return uniq[:24]


def _kb_rank(chunks: List[Dict[str, Any]], query: str,
             top_k: int) -> List[Dict[str, Any]]:
    terms = _kb_terms(query)
    scored: List[Dict[str, Any]] = []
    for ch in chunks:
        low = ch["text"].lower()
        score = sum(low.count(t.lower()) for t in terms)
        if score:
            scored.append({**ch, "score": score})
    scored.sort(key=lambda x: -x["score"])
    return scored[:top_k]


def _kb_external(cmd: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """外部 RAG 程序：stdin 收 JSON，stdout 回 {"chunks":[{"text","source","score"}]}。"""
    res = subprocess.run(shlex.split(cmd), input=json.dumps(payload, ensure_ascii=False),
                         capture_output=True, text=True, timeout=25,
                         cwd=str(Path(__file__).resolve().parents[2]))
    if res.returncode != 0:
        raise RuntimeError(f"RAG 命令退出码 {res.returncode}：{res.stderr.strip()[:200]}")
    data = json.loads(res.stdout or "{}")
    rows = data.get("chunks") if isinstance(data, dict) else data
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        if isinstance(row, dict) and str(row.get("text") or "").strip():
            out.append({"text": str(row["text"]), "source": str(row.get("source") or "external"),
                        "score": row.get("score")})
    return out


def _kb_one_dir(role: str, base: Path, rag: Dict[str, Any], query: str,
                top_k: int, chunk_chars: int) -> Tuple[List[Dict[str, Any]], str, str]:
    """单目录检索：外部 RAG 优先，失败退回本地关键词。返回 (hits, how, degraded)。"""
    hits: List[Dict[str, Any]] = []
    how, degraded = "local", ""
    if rag["cmd"]:
        try:
            hits = _kb_external(rag["cmd"], {"role": role, "dir": str(base), "query": query,
                                             "top_k": top_k, "max_chars": rag["max_chars"]})
            how = "rag-cmd"
        except Exception as exc:  # noqa: BLE001 - RAG 不可用就本地兜底
            degraded = f"外部 RAG 不可用，已退回本地检索（{type(exc).__name__}: {exc}）"
            hits = []
    if not hits:
        chunks = _kb_chunks(base, chunk_chars)
        hits = _kb_rank(chunks, query, top_k)
        how = "local" if not rag["cmd"] else "local-fallback"
        if not hits and len(chunks) <= 5:
            # 小目录（多是岗位纪律）无关键词命中时取前 2 块，避免「配了但从不生效」
            hits = [{**ch, "score": 0} for ch in chunks[:2]]
            how += "（无关键词命中，取目录前 2 块）"
    return hits, how, degraded


def _kb_retrieve(person: Dict[str, Any], params: Dict[str, Any]) -> str:
    """每个角色取自己的知识库 + 绑定的技能摘录：外部 RAG 优先，失败退回本地关键词。

    - 目录来自配置，**支持多个**（`kb` 写列表即可，技能自带一堆库的场景）；
    - 技能只摘指定小节（`skills[].sections`），不整份塞进来；
    - 检索词 = 议题 + Coordinator 分给它的事件 + 本席位关注点；
    - 外部命令失败不阻断辩论，只在返回块里标 `degraded`，绝不编内容。
    """
    cfg = load_config()
    kcfg = kb_cfg(cfg)
    if not kcfg["enabled"]:
        return ""
    role = str(person.get("capability") or "")
    dirs = kb_dirs_for(role, person, cfg)
    specs = skill_specs_for(role, person, cfg)
    if not dirs and not specs:
        return ""
    rag = kcfg["rag"]
    top_k, max_chars, chunk_chars = rag["top_k"], rag["max_chars"], rag["chunk_chars"]
    assigned = params.get("assigned_events") or []
    query = " ".join([str(params.get("topic") or ""),
                      str(person.get("focus") or ""),
                      *[str(it.get("title") or "") for it in assigned[:8]]]).strip()

    hits: List[Dict[str, Any]] = []
    hows: List[str] = []
    degraded: List[str] = []
    shown: List[str] = []
    for raw in dirs:
        try:
            base = kb_guard.resolve_dir(raw)     # 越界/符号链接/不存在都在这里挡住
        except kb_guard.GuardError as exc:
            degraded.append(f"{raw}：{exc}")
            continue
        with kb_guard.locked(role):              # 同一角色串行，不同角色互不阻塞
            got, how, deg = _kb_one_dir(role, base, rag, query, top_k, chunk_chars)
        for hit in got:
            item = dict(hit)
            item["source"] = f"{base.name}/{item.get('source') or 'kb'}"
            hits.append(item)
        shown.append(raw)
        hows.append(how)
        if deg:
            degraded.append(deg)

    hits.sort(key=lambda h: -float(h.get("score") or 0))
    hits = hits[:top_k]
    today = str(params.get("date") or "")[:10]
    skill_text = skill_bind.skill_block(specs, role=role, date=today)
    if not hits and not skill_text:
        if degraded:
            return f"你的知识库：未注入（{'；'.join(degraded)}）；不要假装读过它。"
        return ""

    lines: List[str] = []
    if hits:
        lines.append(f"你的知识库（{'、'.join(shown)}，检索：{'/'.join(sorted(set(hows)))}，"
                     f"命中 {len(hits)} 块）：")
        if degraded:
            lines.append(f"  （{'；'.join(degraded)}）")
        left = max_chars
        for hit in hits:
            text = str(hit.get("text") or "")[:left]
            if not text:
                break
            lines.append(f"【{hit.get('source') or 'kb'}】{text}")
            left -= len(text)
            if left <= 0:
                break
    elif degraded:
        lines.append(f"你的知识库：未注入（{'；'.join(degraded)}）；不要假装读过它。")
    if skill_text:
        lines.append(skill_text)
    return "\n".join(lines)


def _shared_prefix(topic: str, ev: str, note: str = "") -> List[str]:
    """所有角色共用的提示词前缀（服务端前缀缓存靠它命中，必须逐字节一致）。

    任何角色专属内容都不许放进来——一放进来前缀就不一致，缓存直接失效。
    改这段要连同 `_judge_prompt` / `_audit_prompt` 一起改，它们共用同一段前缀。
    """
    parts = [
        f"议题：{topic}",
        "",
        "证据包是全局面，不都是你的：",
        "  · crawl 新闻是全市场抓的、量很大，已由新闻研究员按“对交易的重要性”筛过一轮；",
        "  · 行情是宽基指数，行业只给你自己那一行（sectors 里对应你负责的行业）；",
        "  · 日历是全市场事件。",
        "用法：从全局里挑跟你负责范围有关的用（政策、供需、订单、估值），"
        "跟你无关的别人行情/别行业事件不用硬拉进来；挑不出来就写「我的范围没有证据」，"
        "不许拿全局数据冒充本行业数据，也不许编。",
        "",
        "唯一可信证据（只能引用这里的字段，不许引入外部数字或记忆）：",
        ev,
    ]
    if note:
        parts += ["", f"证据说明：{note}"]
    return parts


def _prompt_for(person: Dict[str, Any], params: Dict[str, Any]) -> str:
    """席位提示词：共享前缀（议题 + 证据）在前，角色专属内容在后。

    顺序就是缓存策略：同一局里 11 次调用共用这段前缀，服务端命中一次后就都按缓存价算。
    """
    topic = str(params.get("topic") or "（未给议题）")
    ev = evidence_text(params.get("evidence"))
    note = str(params.get("evidence_note") or "").strip()
    transcript = str(params.get("transcript") or "").strip()
    prior = str(params.get("prior") or "").strip()
    rnd = params.get("round") or 1
    checklist = "\n".join(f"  {i}. {c}" for i, c in enumerate(person["checklist"], 1))
    side = person.get("side") or ""
    if side == "BULL":
        stance_hint = ("你这一席负责**支持**（BULL）：给出该做的理由与触发条件，"
                       "但不许编证据。")
        seat_line = f"你是{side}席，改主意也要说清依据"
    elif side == "BEAR":
        stance_hint = ("你这一席负责**反对**（BEAR）：专挑站不住的地方，给出证伪阈值。"
                       "**每条质疑都必须写成**「结论：推翻/降档/维持 + 证据：<字段>=<数值><单位>（<日期>）」。"
                       "例如要反驳“加息不影响”，就得拿出「证据：MA40=135.542 > MA160=135.426（2026-11-27），"
                       "均线未下穿」。拿不出可核对的事实，只能写「证据不足：维持对方结论」，"
                       "不许只凭立场反驳。")
        seat_line = f"你是{side}席，改主意也要说清依据"
    else:
        stance_hint = ("你是**行业分析师**（不预设立场）：只就行业景气、价格/订单、"
                       "政策边际与估值位置给判断；可以给倾向，但要写清成立条件与证伪阈值；"
                       "不许编证据，也不替多空双方站台。")
        seat_line = "倾向可以有，但要写清条件；没有行业数据就直说缺"
    focus = str(person.get("focus") or "").strip()

    parts = _shared_prefix(topic, ev, note)
    parts += [
        "",
        f"你的身份：{person['name']} —— {focus or '本席位研究员'}。{stance_hint}",
        f"你的席位：{person['name']}（{side}）。",
    ]
    assigned = params.get("assigned_events") or []
    if assigned:
        parts += ["", f"Coordinator 分给你的事件（{len(assigned)} 条；先判断是否落到你的范围）："]
        parts += [f"  - {str(it.get('title') or '')}（{it.get('published') or ''}）"
                  for it in assigned[:8]]
    kb = _kb_retrieve(person, params)
    if kb:
        # kb 自带“你的知识库（目录，检索方式，命中块数）”表头，这里不再加一层。
        parts += ["", kb]
    parts += ["", f"本轮第 {rnd} 轮。你的必查项：", checklist]
    feedback = str(params.get("supervisor_feedback") or "").strip()
    if feedback:
        parts += ["", "经理/监理上一轮的复核（必须回应：接受哪条、反驳哪条）：",
                  feedback[-1500:]]
    if transcript:
        parts += ["", "此前各席发言（可反驳，但要指名）：", transcript[-3500:]]
    elif prior:
        parts += ["", f"上一位说的是：{prior[-1200:]}"]
    parts += [
        "",
        "只输出三行，不要寒暄、不要复述证据全文：",
        f"立场：BULL / BEAR / NEUTRAL（{seat_line}）",
        "依据：（≤3 条，每条必须写明引用了哪个证据字段）",
        "证伪条件：（什么情况发生就说明你这个立场错了）",
        "",
        "日历必查：证据里若出现 calendar.*，必须点名当日与未来 3 个交易日的预定事件"
        "（指数调仓、期权到期、重要数据或会议），并写明它对资金面与节奏的影响；"
        "证据里没有日历就写「日历待补」，不许凭记忆补日期。",
    ]
    return "\n".join(parts)


def _simulated(person: Dict[str, Any], reason: str) -> Dict[str, Any]:
    """模拟发言要短：它只为验证链路，不该把 token 预算撑爆。"""
    short = str(reason or "端点未配置")
    if len(short) > 60:
        short = short[:57] + "…"
    return {"text": (f"{SIM_TAG} 立场：NEUTRAL / 依据：{person['focus'][:24]}…待补"
                     f"（{short}）/ 证伪条件：补齐证据后重跑"),
            "simulated": True, "reason": reason or "端点未配置"}


def speak(person: Dict[str, Any], params: Dict[str, Any],
          ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """一个席位的发言：有模型走模型，没模型走显式模拟，绝不伪造观点。

    返回 dict：`text` 给引擎取正文，`stance` 给引擎判收敛（只有明确看多/看空才填）。
    """
    system = PANEL_SYSTEM
    profile = _profile_for(person, params)
    usage: Dict[str, int] = {}

    def _acc_usage(src: Any) -> None:
        """把本次调用的 token 记进来（含证据重试）；上层的成本账要按模型折算。"""
        for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
            try:
                usage[key] = int(usage.get(key) or 0) + int((src or {}).get(key) or 0)
            except (TypeError, ValueError):
                continue

    res = _ask_llm(profile, system, _prompt_for(person, params))
    if res.get("degraded") or not str(res.get("text") or "").strip():
        return _simulated(person, str(res.get("reason") or ""))
    _acc_usage(res.get("usage"))

    text = str(res["text"])
    if text.lstrip().startswith("{"):      # 模型偶尔回 JSON：取正文/立场，别把花括号甩进报告
        try:
            packed = json.loads(text)
        except ValueError:
            packed = None
        if isinstance(packed, dict):
            inner = str(packed.get("text") or packed.get("content") or "").strip()
            if inner:
                text = inner
            hint = str(packed.get("stance") or packed.get("position") or "").upper()
            if hint in STANCE_TO_ENGINE:
                text = f"立场：{hint}\n{text}"
    verdict = evidence.check(text)
    if (not verdict["ok"]) and person.get("side") == "BEAR" and bool(params.get("evidence_retry", True)):
        retry = _ask_llm(profile, system, _prompt_for(person, params) + evidence.retry_hint(verdict["missing"]))
        retry_text = str(retry.get("text") or "")
        if retry_text.strip() and not retry.get("degraded"):
            text = retry_text
            res = retry
            _acc_usage(res.get("usage"))
            verdict = evidence.check(text)
    label = _pick_stance(text)
    out: Dict[str, Any] = {"text": text, "stance_raw": label,
                           "profile": profile, "model": res.get("model") or "",
                           "usage": usage}
    evidence.attach(out, text)
    if not verdict["ok"]:
        out["evidence_note"] = ("未达标：" + "；".join(verdict["missing"]))
    if label in STANCE_TO_ENGINE:
        out["stance"] = STANCE_TO_ENGINE[label]
    return out


# ───────────────────────────────────────────── 4. 裁决官
def _judge_prompt(params: Dict[str, Any]) -> str:
    topic = str(params.get("topic") or "（未给议题）")
    ev = evidence_text(params.get("evidence"))
    note = str(params.get("evidence_note") or "").strip()
    transcript = str(params.get("transcript") or "")
    kb = _kb_retrieve(JUDGE, params)
    parts = _shared_prefix(topic, ev, note)
    if kb:
        parts += ["", kb]
    parts += [
        "",
        "各席发言（压缩稿）：", transcript[-5000:] or "（无）",
        "",
        "你是 Supervisor（经理/终审）。四行，不写客套话：",
        "裁决：BULL / BEAR / NEUTRAL（三选一）",
        "置信度：0-1 之间的小数（关键依据里若有一条来自“无证据”的席位，置信度不得高于 0.5）",
        "关键依据：（≤3 条，指名哪一席、并写出那条证据的字段与数值；"
        "某席只表态没给证据就写明“该席无证据”，其意见不得作为主要依据）",
        "证伪触发：（1-3 个可观测阈值，触发即推翻本次裁决）",
        "时间窗矩阵（三行，不许合并）：T+1 至 T+3：方向/置信度/依据；"
        "2 至 4 周：方向/置信度/依据；下一财报或政策窗口（不超过 90 天）：方向/置信度/依据。"
        "三档可以相反（例如短空长多），但要说清转折靠什么信号确认",
        "决策有效期：本次裁决在哪个事件或指标出现后自动失效（一句话，"
        "指向证据包日历里的日期或字段，不许写“视情况而定”）",
        "下一验证点：（1-3 条，格式 date / metric / threshold / verify；"
        "日期只能来自证据包的日历（含财报日历），没有就写“无”，不许凭记忆补）",
    ]
    return "\n".join(parts)


def verdict(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Supervisor：把模型的 BULL/BEAR/NEUTRAL 翻成引擎的 decision，只翻词不改结论。"""
    system = PANEL_SYSTEM
    res = _ask_llm(_profile_for(JUDGE, params), system, _judge_prompt(params))
    if res.get("degraded") or not str(res.get("text") or "").strip():
        return {"text": f"{SIM_TAG} 裁决：NEUTRAL（未配 judge_pro 端点，不构成裁决）",
                "decision": "MODIFY", "stance_raw": "NEUTRAL", "converged": False,
                "simulated": True, "reason": str(res.get("reason") or "端点未配置")}

    text = str(res["text"])
    label = _pick_stance(text)
    conf = _CONF_RE.search(text)
    return {"text": text,
            "decision": VERDICT_TO_ENGINE.get(label, "MODIFY"),
            "stance_raw": label,
            "confidence": conf.group(1) if conf else "",
            "converged": False,          # 收敛交给引擎的 stop_on_consensus 判
            "profile": _profile_for(JUDGE, params),
            "model": res.get("model") or "",
            "usage": dict(res.get("usage") or {})}


def _audit_prompt(params: Dict[str, Any]) -> str:
    topic = str(params.get("topic") or "（未给议题）")
    ev = evidence_text(params.get("evidence"))
    note = str(params.get("evidence_note") or "").strip()
    transcript = str(params.get("transcript") or "")
    kb = _kb_retrieve(AUDIT, params)
    parts = _shared_prefix(topic, ev, note)
    if kb:
        parts += ["", kb]
    parts += [
        "",
        "经理与质询方的辩论（压缩稿）：", transcript[-4000:] or "（无）",
        "",
        "你是**审计/风控**，不是经理：只做独立复核，不替他改方向。四行，不要客套：",
        "审计结论：通过 / 有条件通过 / 驳回（三选一）",
        "风险点：（≤3 条，指名哪条证据没被用上、哪条假设没被验证）",
        "必须补的条件：（1-3 个可观测条件，补不上就不该执行）",
        "对仓位/节奏的要求：（不超过两句）",
    ]
    return "\n".join(parts)


def audit_review(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    res = _ask_llm(str(params.get("profile") or AUDIT["profile"]),
                   PANEL_SYSTEM,
                   _audit_prompt(params))
    text = str(res.get("text") or "")
    if res.get("degraded") or not text.strip():
        return {"degraded": True, "text": "", "name": AUDIT["name"],
                "reason": res.get("reason") or "", "profile": AUDIT["profile"]}
    return {"degraded": False, "text": text, "name": AUDIT["name"],
            "model": res.get("model") or "", "profile": AUDIT["profile"]}


# ───────────────────────────────────────────── 5. 检索（框架内）
ITEM_TEXT_KEYS = ("summary", "text", "content", "digest")
ITEM_TIME_KEYS = ("published", "published_at", "publish_time", "datetime", "time")
#: 仓库根：`config/keywords/news.json` 在这里（examples/detective_panel → 上两级）
_REPO_ROOT = Path(__file__).resolve().parents[2]


def split_keywords(value: Any) -> List[str]:
    """关键词：逗号/顿号/分号/空白都当分隔符，去重保序。"""
    if isinstance(value, (list, tuple)):
        raw = [str(v) for v in value]
    else:
        raw = re.split(r"[,，、;；\s]+", str(value or ""))
    out: List[str] = []
    for item in raw:
        key = item.strip()
        if key and key not in out:
            out.append(key)
    return out


#: 简称 → 通稿里常见的全称（新京报式标题写「国务院常务会议」，只用简称会漏）
KEYWORD_ALIASES: Dict[str, List[str]] = {
    "国常会": ["国务院常务会议", "常务会议", "国务院会议"],
    "央行": ["中国人民银行", "人民银行"],
    "证监会": ["中国证监会"],
    "发改委": ["国家发展和改革委员会"],
    "美联储": ["Federal Reserve", "联储"],
    "降准": ["存款准备金率"],
    "降息": ["LPR", "政策利率", "中期借贷便利"],
    "两会": ["全国人民代表大会", "中国人民政治协商会议"],
}


def expand_keywords(keywords: List[str]) -> List[str]:
    """把简称展开成「简称 + 全称」，命中只看包含关系，多几个词不加钱。"""
    out = list(keywords)
    for kw in keywords:
        for alias in KEYWORD_ALIASES.get(kw, []):
            if alias not in out:
                out.append(alias)
    return out


def _item_text(item: Dict[str, Any]) -> str:
    """条目正文：不同源字段名不一样（summary / text / content …）。"""
    for key in ITEM_TEXT_KEYS:
        val = str(item.get(key) or "").strip()
        if val:
            return val
    return ""


def _item_time(item: Dict[str, Any]) -> str:
    for key in ITEM_TIME_KEYS:
        val = str(item.get(key) or "").strip()
        if val:
            return val
    return ""


def news_digest(items: List[Dict[str, Any]], limit: int = 12,
                titles_only: bool = False) -> str:
    """把检索结果压成一段可塞进证据包的文本（标题·来源·时间·摘要·链接）。

    `titles_only=True` 时只留「标题｜来源｜时间」——无关键词扫全池时用，
    80 条标题约 3.5k 字符，比带摘要省一个数量级。
    """
    rows: List[str] = []
    for item in items[:limit]:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        bits = [title]
        for extra in (str(item.get("source") or "").strip(), _item_time(item)):
            if extra:
                bits.append(extra)
        line = "｜".join(bits)
        if not titles_only:
            body = _item_text(item)
            if body:
                line += f"：{body[:160]}"
            url = str(item.get("url") or "").strip()
            if url:
                line += f"（{url}）"
        rows.append(f"- {line}")
    return "\n".join(rows)


def _items_from_payload(payload: Any) -> List[Dict[str, Any]]:
    """容错：list / {"items"|"results"|"data"|"events"|"articles"} / task 快照。"""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("items", "results", "data", "events", "articles"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        result = payload.get("result")
        if result is not None:
            return _items_from_payload(result)
    return []


class NewsSearcher:
    """检索官：Hub 的 `search/*` → 取数命令 → 新闻池文件；都没有就明说。"""

    def __init__(self, client: Any = None, via: str = "search",
                 action: str = "search", limit: int = 12) -> None:
        self.client = client
        self.via = via
        self.action = action
        self.limit = max(1, int(limit))
        #: 来自 search/* 能力的结果已由检索服务做语义匹配（大模型搜索），
        #: 再用关键词包含过滤会把「国务院常务会议」这类不含简称的命中剔掉，故默认信任。
        self.trust_search: bool = True
        #: 行情不在这里取：点位、MA40、成交额、两融等由调用方自己算好，
        #: 经 `--evidence` 的 market 字段传入。新闻源只负责新闻。

    # -- 四种取数路径 -------------------------------------------------
    def _from_capability(self, keywords: List[str]) -> Tuple[List[Dict[str, Any]], str]:
        if self.client is None:
            return [], "没有 Hub 客户端（未经 runtime 注册）"
        items: List[Dict[str, Any]] = []
        for kw in keywords:
            task = self.client.submit(self.via, self.action,
                                      {"query": kw, "keywords": keywords,
                                       "limit": self.limit},
                                      wait=True, timeout_s=120)
            if not isinstance(task, dict) or task.get("state") != "succeeded":
                return items, f"`{self.via}/{self.action}` 调用失败：{(task or {}).get('error')}"
            items.extend(_items_from_payload(task.get("result")))
        return items, f"hub:{self.via}/{self.action}"

    def _from_cmd(self, params: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
        cmd = str(params.get("cmd") or os.environ.get("NEWS_FETCH_CMD") or "").strip()
        if not cmd:
            return [], "未配置取数命令（NEWS_FETCH_CMD 或参数 cmd）"
        timeout = float(params.get("cmd_timeout") or 180)
        try:
            proc = subprocess.run(shlex.split(cmd), capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            return [], f"取数命令超时（>{timeout:.0f}s）"
        except (OSError, ValueError) as exc:
            return [], f"取数命令起不来：{type(exc).__name__}: {exc}"
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[:200]
            return [], f"取数命令退出码 {proc.returncode}：{tail}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return [], "取数命令的 stdout 不是 JSON"
        return _items_from_payload(data), "cmd"

    def _from_feed_file(self, params: Dict[str, Any] | None = None
                        ) -> Tuple[List[Dict[str, Any]], str]:
        """新闻池文件：参数 `file`（`--news-file`）优先，其次 `NEWS_FEED_FILE`。

        以前只认环境变量，`--news-file` 传了等于没传（review 抓到的静默失效）。
        """
        path = str((params or {}).get("file") or os.environ.get("NEWS_FEED_FILE") or "")
        if not path:
            return [], "未给新闻池文件（参数 file 或 NEWS_FEED_FILE）"
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return [], f"新闻池文件读不了：{exc}"
        if isinstance(data, list):
            data = {"items": data}
        return _items_from_payload(data), f"file:{path}"

    def _from_text(self, params: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
        """直接把一段文本当新闻（`--news`）：一行一条，标题取前 80 字。"""
        text = str(params.get("text") or "").strip()
        if not text:
            return [], "没有文本新闻（text）"
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        items = [{"title": ln[:80], "summary": ln, "source": "inline"} for ln in lines[:40]]
        return items, "text"

    # -- 过滤：关键词命中 title 或正文即保留；同标题只留一条 -----------
    def _filter(self, items: List[Dict[str, Any]],
                keywords: List[str],
                limit: Optional[int] = None) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        seen = set()
        for item in items:
            text = f"{item.get('title') or ''} {_item_text(item)}"
            if keywords and not any(k in text for k in keywords):
                continue
            key = str(item.get("title") or "")[:60]
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            kept.append(item)
        return kept[: (limit or self.limit)]

    # -- 「必须当天公布」：从 news.json 读 same_day 组（同一套匹配规则） --------
    def _same_day_spec(self, params: Dict[str, Any]) -> Tuple[Optional[KeywordSet], str, str]:
        """返回 (关键词表, 当天, 配置来源)。

        用 `KeywordSet` 而不是裸词表：`require` / `exclude` / ASCII 词边界都与框架层
        一致，panel-news 与 `NewsWatchFramework` 不会各判一套。
        `params.same_day=False` 显式关掉；配置读不到就返回 None（少一道闸，但记下
        `same_day_config` 让调用方看得见，不假装过滤过）。
        """
        if params.get("same_day") is False:
            return None, "", "disabled（params.same_day=false）"
        path = str(params.get("keyword_config")
                   or os.environ.get("NEWS_KEYWORD_CONFIG")
                   or (_REPO_ROOT / "config" / "keywords" / "news.json"))
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, "", f"{path}（读不了：{type(exc).__name__}）"
        kwset = KeywordSet.from_dict(data, name="news")
        if not any(g.same_day for g in kwset.groups):
            return None, "", f"{path}（没有 same_day 组）"
        day = str(params.get("today") or "").strip() or today_str()
        return kwset, day, path

    def _filter_grouped(self, items: List[Dict[str, Any]],
                        keywords: List[str], kwset: Optional[KeywordSet], day: str,
                        stale: List[Dict[str, Any]],
                        limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """用户词命中即留；**只**命中「必须当天」组时，发布时间必须是当天。

        `require` / `exclude` 由 `KeywordSet.match` 统一判，与框架层同口径。
        无发布时间的条目算"无法证明是当天"→ 丢，但记进 `stale` 供审计
        （"没有时间"与"不是今天"必须分得清，不静默吞）。
        """
        kept: List[Dict[str, Any]] = []
        seen = set()
        for item in items:
            text = f"{item.get('title') or ''} {_item_text(item)}"
            if not any(k in text for k in keywords):
                hits = [h for h in (kwset.match(text) if kwset is not None else [])
                        if h.get("same_day")]
                if not hits:
                    continue
                ts = item_time(item)
                same = is_same_day(ts, day)
                if same is not True:
                    stale.append({
                        "title": str(item.get("title") or "")[:60],
                        "published": ts,
                        "group": hits[0]["group"], "keyword": hits[0]["keyword"],
                        "why": ("无发布时间，无法证明是当天公布" if same is None
                                else f"发布于 {published_day(ts)}，不是 {day}")})
                    continue
            key = str(item.get("title") or "")[:60]
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            kept.append(item)
        return kept[: (limit or self.limit)]

    def collect(self, params: Dict[str, Any]) -> Dict[str, Any]:
        keywords = expand_keywords(split_keywords(params.get("keywords")))
        # 无关键词扫全池：用户不知道自己该给什么词时用（PANEL_SCAN_ALL=1 或 params.scan_all）
        scan_all = bool(params.get("scan_all")) or os.environ.get("PANEL_SCAN_ALL") == "1"
        # 宏观数据类词（news.json 的 same_day 组）默认并入监控：只认当天发布
        same_kwset, day, same_cfg = self._same_day_spec(params)
        if not keywords and not scan_all and not same_kwset:
            return {"events": [], "degraded": True, "collector": "panel-news",
                    "reason": "未给关键词（keywords），且没有可用的 same_day 词表",
                    "keywords": []}

        items: List[Dict[str, Any]] = []
        source = ""
        errors: List[str] = []

        if params.get("via", True) is not False:
            got, note = self._from_capability(keywords)
            if got:
                items, source = got, note
            else:
                errors.append(note)
        if not items:
            got, note = self._from_cmd(params)
            if got:
                items, source = got, note
            else:
                errors.append(note)
        if not items:
            got, note = self._from_text(params)
            if got:
                items, source = got, note
            else:
                errors.append(note)
        if not items:
            got, note = self._from_feed_file(params)
            if got:
                items, source = got, note
            else:
                errors.append(note)

        if not items:
            return {"events": [], "degraded": True, "collector": "panel-news",
                    "keywords": keywords,
                    "reason": "没有可用的取数源：" + "；".join(errors)}

        # 来自 search/* 能力的结果已由检索服务做语义匹配，不再按关键词包含二次削减
        trust = self.trust_search and source.startswith("hub:")
        stale: List[Dict[str, Any]] = []
        if trust or scan_all:
            kept = self._filter(items, [], limit=80 if scan_all else None)
            filter_note = ("scan_all（无关键词，全池标题清单）" if scan_all
                           else "trusted（检索服务已语义匹配，不再按包含二次削减）")
        else:
            kept = self._filter_grouped(items, keywords, same_kwset, day, stale)
            filter_note = "keyword+same_day（本地包含匹配；宏观数据只认当天发布）"
        digest = news_digest(kept, max(self.limit, 80) if scan_all else self.limit,
                             titles_only=scan_all)
        return {"events": kept, "scanned": len(items), "kept": len(kept),
                "collector": "panel-news", "source": source,
                "keywords": keywords, "degraded": not kept,
                "same_day_dropped": len(stale),
                "same_day_keywords": (sum(len(g.keywords) for g in same_kwset.groups
                                          if g.same_day) if same_kwset else 0),
                "same_day_config": same_cfg, "today": day, "stale": stale[:10],
                "filter": filter_note,
                "reason": "" if kept else "有回包，但没有命中关键词的条目",
                "digest": digest}


# ───────────────────────────────────────────── 6. 报告器
def _kb_role_lines() -> List[str]:
    """报告用：每个角色自己的知识库目录 + 当前检索方式（不读内容，只看配置）。"""
    cfg = load_config()
    k = kb_cfg(cfg)
    if not k["enabled"]:
        return ["- 已关闭（`kb.enabled=false`）：所有角色都不注入知识库"]
    rag = k["rag"]
    how = (f"外部 RAG 命令 `{rag['cmd']}`" if rag["cmd"]
           else "本地关键词检索（配上 `kb.rag.cmd` 即换外部 RAG）")
    lines = [f"- 检索：{how}；top_k={rag['top_k']}，每块≤{rag['chunk_chars']} 字，"
             f"注入≤{rag['max_chars']} 字"]
    for role, path in (k["dirs"] or {}).items():
        lines.append(f"- `{role}` → `{path}`")
    return lines


#: 事件研究最多列几个篮子：每篮子一行 × 3 个窗口 + 一行分位，再多就把别的节淹掉。
#: 缺省值；要改走 `config/detective_panel.json` 的 `tool_roles.event_study.max_baskets`。
EVENT_STUDY_MAX_BASKETS = 8


def _event_study_max_baskets() -> int:
    """渲染上限：`tool_roles.event_study.max_baskets`，缺省 8（#112 问题 6）。

    只影响报告里列几行，不影响 `EventStudy.run` 的算数。配错（非正整数）
    回落缺省——一个笔误不该把整篇报告干掉。
    """
    try:
        cfg = load_config()
        raw = ((cfg.get("tool_roles") or {}).get("event_study") or {}).get("max_baskets")
        if isinstance(raw, bool):
            return EVENT_STUDY_MAX_BASKETS
        value = int(raw)
    except (AttributeError, TypeError, ValueError):
        return EVENT_STUDY_MAX_BASKETS
    return value if value > 0 else EVENT_STUDY_MAX_BASKETS


#: 表格里窗口 id 的显示名（其它 id 原样出）
_WIN_LABEL = {"t0": "t0", "t1_t3": "t1–t3", "t3_t20": "t3–t20"}

#: 事件研究表下口径注（#112 方案 C）：报告层不重算、可复算、0 token、缺值不补 0
ES_TABLE_NOTE = ("口径：表内百分比来自同一次 `EventStudy.run`，报告层不重算、不补数；"
                 "`—` 表示样本不足（历史分位 < 5）或事件后交易日不够（窗口越界截到最近交易日），"
                 "不补 0；同一组输入重跑可得同一张表（0 token）。")


def _fmt_pct(value: Any, signed: bool = True) -> str:
    """百分比渲染：非数字一律「—」。缺失不是 0（0% 会被读成「史上最弱」）。"""
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value * 100:+.2f}%" if signed else f"{value * 100:.2f}%"


def _event_study_lines(es: Dict[str, Any]) -> List[str]:
    """事件研究结果 → 表格（#112 方案 C）：篮子 × 窗口，横向可比，缺值写「—」。

    三态分开写：跳过是「未运行」，降级是「未产出」且**不出表、不出数**，
    只有正常才摆表。表前表后各留一个空行——GFM 会把紧贴列表项的表格
    渲染成普通文字（#108 踩过）。
    """
    if es.get("skipped"):
        return [f"- 未运行：{es.get('reason') or '未给输入'}"]
    if es.get("degraded") or es.get("ok") is False:
        return [f"- 未产出：{es.get('reason') or es.get('error') or '原因未给'}",
                "- 口径：缺价格/篮子/事件日之一就不出表——半套输入算出来的数会被当结论读"]
    windows = [str(w.get("id") or f"t{w.get('end')}")
               for w in (es.get("windows") or [])]
    baskets = es.get("baskets") or []
    limit = es.get("max_baskets")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        limit = EVENT_STUDY_MAX_BASKETS
    labels = [_WIN_LABEL.get(w, w) for w in windows]
    lines: List[str] = [""]                       # 表前空行（GFM）
    lines.append("| 篮子 | 成分 | " + " | ".join(labels) + " | 历史分位 |")
    lines.append("| --- | --- | " + " | ".join(["---"] * len(windows)) + " | --- |")
    for b in baskets[:limit]:
        ret = b.get("returns") or {}
        excess = b.get("excess") or {}
        pct = b.get("pctile") or {}
        cells = []
        for wid in windows:
            r, e = ret.get(wid), excess.get(wid)
            cells.append("—" if r is None and e is None
                         else f"{_fmt_pct(r)} / {_fmt_pct(e)}")
        got = [f"{_WIN_LABEL.get(w, w)} {pct[w] * 100:.0f}%"
               for w in windows if isinstance(pct.get(w), (int, float))]
        lines.append(f"| {b.get('name') or '—'} | {b.get('n') or 0} 只 | "
                     + " | ".join(cells) + f" | {'、'.join(got) if got else '—'} |")
    lines.append("")                              # 表后空行（GFM）
    bench = (es.get("benchmark") or {}).get("symbol") or "equal_weight"
    lines.append(f"事件日 {es.get('event_day') or '—'} · 基准 {bench} · "
                 f"{len(baskets)} 个篮子 / {len(windows)} 个窗口")
    if len(baskets) > limit:
        lines.append(f"篮子共 {len(baskets)} 个，下面只列前 {limit} 个")
    missing = sorted({m for b in baskets for m in (b.get("missing") or [])})
    if missing:
        lines.append(f"缺数据：{'、'.join(missing[:6])}")
    lines.append(ES_TABLE_NOTE)
    return lines


#: 情景表下口径注（#112 方案 C）
SC_TABLE_NOTE = ("口径：合成权重 = Σ 情形概率 × 该情形下权重，报告层不重算；"
                 "概率与权重不合计 100% 时整表不出现（只留原因）；"
                 "同一组输入重跑可得同一张表（0 token）。")


def _scenario_lines(sc: Dict[str, Any]) -> List[str]:
    """情景合成结果 → 表格（#112 方案 C）：情形 × 读法 + 合成行。

    降级时**整表不出现**：概率/权重不合计 100% 时算出来的权重表是错的，
    摆出来就会被当结论读。跳过（未运行）与降级（未产出）分开写。
    """
    if sc.get("skipped"):
        return [f"- 未运行：{sc.get('reason') or '未给输入'}"]
    comp = sc.get("compose") or {}
    if sc.get("degraded") or sc.get("ok") is False:
        reason = sc.get("reason") or "；".join(comp.get("problems") or []) or "原因未给"
        return [f"- 未产出：{reason}",
                "- 口径：概率/权重不合计 100% 时照算并标问题，但不摆合成表"
                "（一个百分比都不出）"]
    rows = comp.get("scenarios") or []
    composite = comp.get("composite") or {}
    readings = [str(r.get("reading")) for r in (comp.get("ranked") or [])] \
        or list(composite)
    lines: List[str] = [""]                       # 表前空行（GFM）
    lines.append("| 情形 | 概率 | " + " | ".join(readings) + " |")
    lines.append("| --- | --- | " + " | ".join(["---"] * len(readings)) + " |")
    no_weights = False
    for s in rows:
        w = s.get("weights") or {}
        if not w:
            no_weights = True
        cells = [_fmt_pct(w.get(r), signed=False) for r in readings]
        lines.append(f"| {s.get('id')}（{s.get('label') or '—'}） | "
                     f"{float(s.get('prob') or 0):.0%} | "
                     + " | ".join(cells) + " |")
    lines.append("| **合成** | 100% | "
                 + " | ".join(f"**{_fmt_pct(composite.get(r), signed=False)}**"
                              for r in readings) + " |")
    lines.append("")                              # 表后空行（GFM）
    if comp.get("dominant"):
        lines.append(f"主导读法 **{comp.get('dominant')}**"
                     f"（{float(comp.get('dominant_share') or 0) * 100:.2f}%）")
    sens = sc.get("sensitivity") or {}
    if sens.get("note"):
        delta = sens.get("delta")
        lines.append(f"敏感性：{sens.get('note')}"
                     f"（±{delta if delta is not None else '—'} 概率扰动，"
                     f"翻转 {len(sens.get('flips') or [])} 次）")
    if no_weights:
        lines.append("权重未回传：该情形只有概率，表内按 `—` 出（`compose()` 需带上 weights）")
    if sc.get("compare"):
        lines.append("相对起点：见 `scenario.compare`（起点权重对比）")
    lines.append(SC_TABLE_NOTE)
    return lines


class DetectivePanelReporter(MarkdownReporter):
    """只实现 `sections()`：标题/时间由基类处理。"""

    name = "detective-md"
    project = "detective-panel"
    title = "多席评议裁决"

    def sections(self, context: Dict[str, Any]) -> List[Any]:
        panel = context.get("panel") or {}
        topic = context.get("topic") or "（未给议题）"
        mode = str(panel.get("mode") or "panel")
        decision = str(panel.get("decision") or "MODIFY")
        transcript = panel.get("transcript") or []
        judge = panel.get("judge") or {}
        judge_text = str(judge.get("text") or "")
        simulated = (any(str(t.get("text") or "").startswith(SIM_TAG) for t in transcript)
                     or judge_text.startswith(SIM_TAG))

        speakers: List[str] = []
        seen = set()
        for item in transcript:
            name = item.get("speaker") or "-"
            if name in seen and item.get("round") != 1:
                continue
            seen.add(name)
            first = str(item.get("text") or "").replace("\n", " ")
            stance = STANCE_TO_READABLE.get(str(item.get("stance") or ""), "不表态")
            speakers.append(f"- `{item.get('round')}轮` **{name}**（{stance}）：{first[:160]}")

        evidence = context.get("evidence") or {}
        ev_lines: List[str] = []
        market = evidence.get("market") or {}
        spot = market.get("spot") or {}
        if spot:
            parts = []
            for name, v in spot.items():
                chg = v.get("chg_pct")
                parts.append(f"{name} {v.get('close')}"
                             + (f"({chg:+.2f}%)" if isinstance(chg, (int, float)) else ""))
            ev_lines.append(f"- 行情（as_of {market.get('as_of') or '—'}）：" + "、".join(parts))
        sectors = evidence.get("sectors") or {}
        for name, v in (sectors.get("items") or {}).items():
            ev_lines.append(f"- 行业 {name}（{v.get('code')}）：收 {v.get('close')}，"
                            f"当日 {v.get('chg_pct')}%，20 日 {v.get('ret20')}%，"
                            f"距 MA20 {v.get('dev_ma20_pct')}%")
        hist = market.get("history") or {}
        ma_parts = [f"{k} MA40 {v.get('ma40')}（偏离 {v.get('dev_ma40_pct')}%）"
                    for k, v in list(hist.items())[:4] if v.get("ma40") is not None]
        if ma_parts:
            ev_lines.append("- 均线：" + "；".join(ma_parts))
        for item in (evidence.get("calendar") or [])[:8]:
            note = str(item.get("note") or "").strip()
            ev_lines.append(f"- 日历 {item.get('date')}：{item.get('event')}"
                            + (f"（{note[:120]}）" if note else ""))
        brief_chars = len(str(evidence.get("supervisor_brief") or ""))
        if brief_chars:
            ev_lines.append(f"- 送审件：{brief_chars} 字（handoff/pack）")
        digest = str(evidence.get("events_digest") or "").strip()

        views = panel.get("views") or []
        duel = panel.get("debate") or {}
        if views:
            speaker_sec: Any = (f"研究员观点（{len(views)} 位，各出各的）",
                                [f"- **{v.get('speaker')}**（"
                                 f"{STANCE_TO_READABLE.get(str(v.get('stance') or ''), '不表态')}）："
                                 f"{str(v.get('text') or '').replace(chr(10), ' ')[:160]}"
                                 for v in views])
        else:
            speaker_sec = ("各席发言（每席首轮）", speakers)

        sections: List[Any] = [
            ("议题", [f"- {topic}",
                      f"- 出席：{'、'.join(panel.get('participants') or []) or '—'}",
                      f"- 轮次：{panel.get('rounds')} 轮 / {panel.get('speeches')} 条发言",
                      f"- 运行口径：{mode}"
                      + ("（**含模拟发言，结论不作数**）" if simulated else "（模型实跑）")]),
        ]
        if ev_lines:
            sections.append(("证据与日历", ev_lines))
        if digest:
            cut = re.sub(r"(?m)^#{1,6}\s*", "", digest)
            cut = cut if len(cut) <= 1600 else cut[:1600] + " …"
            sections.append(("当日事件摘要（事件官）", [cut]))

        # 新闻评估：几百条新闻先打分，只把重要的送进评议
        triage = context.get("triage") or {}
        kept = triage.get("kept") or []
        if triage:
            lines = [f"- 扫描 {triage.get('scanned')} 条 → **重要 {len(kept)} 条** / "
                     f"丢弃 {triage.get('dropped')} 条（阈值 {triage.get('min_score')}，"
                     f"上限 {triage.get('limit')}；{triage.get('batch_minutes') or '—'} 分钟/批"
                     f"，{triage.get('batches') or '—'} 批）"]
            if triage.get("degraded"):
                lines.append(f"- 注意：模型未参与评估（{triage.get('reason') or 'degraded'}），"
                             "下面是按上游分值兜底的排序")
            for it in kept[:12]:
                lines.append(f"- `{it.get('importance')}/10` **{it.get('title')}**"
                             f"（{it.get('impact') or 'neutral'}）："
                             f"{it.get('why') or '—'}")
            if not kept:
                lines.append("- 没有过线的新闻：本轮评议只用行情与日历，不硬凑新闻")
            sections.append(("新闻评估（重要性过滤）", lines))

        # 分发 → 观点 → 辩论 → 审计 → 裁决，按真实链路顺序排
        routing = panel.get("routing") or {}
        if routing:
            lines = [f"- 命中：{routing.get('matched') or {}}",
                     f"- 未命中（直接给经理）：{len(routing.get('unmatched') or [])} 条"
                     + (f"：{'、'.join(routing.get('unmatched')[:5])}"
                        if routing.get("unmatched") else "")]
            sections.append(("事件分发（Coordinator → 研究员）", lines))

        kb_lines = _kb_role_lines()
        if kb_lines:
            sections.append(("角色知识库（每个角色自己的目录）", kb_lines))

        sections.append(speaker_sec)

        if duel.get("transcript"):
            dlines = [f"- R{t.get('round')} **{t.get('speaker')}**："
                      f"{str(t.get('text') or '').replace(chr(10), ' ')[:140]}"
                      for t in duel["transcript"][:24]]
            sections.append((f"经理 × Debate 辩论（{duel.get('rounds')} 轮）", dlines))

        audit = panel.get("audit") or {}
        if audit:
            alines = [f"- {line}" for line in str(audit.get("text") or "").splitlines()
                      if line.strip()][:8] or ["- （审计未给出内容）"]
            sections.append(("审计/风控意见", alines))

        # 验证清单：验证官排出的「何时看什么才算对错」，放在裁决前
        raw_v = context.get("verifications") or panel.get("verifications") or {}
        if isinstance(raw_v, dict):
            vrows = raw_v.get("verifications") or []
            vmeta = raw_v.get("meta") or {}
        else:
            vrows, vmeta = list(raw_v or []), {}
        if vrows:
            vlines: List[str] = []
            for item in vrows[:12]:
                tag = "事实" if item.get("kind") == "fact" else "窗口"
                vlines.append(
                    f"- `{item.get('date')}` **{item.get('event') or '—'}**"
                    f"｜指标 {item.get('metric') or '—'}"
                    f"｜阈值 {item.get('threshold') or '待定'}｜{tag}"
                    + (f"｜来自：{str(item.get('from_which_claim') or '')[:60]}"
                       if item.get("from_which_claim") else ""))
            if vmeta.get("unverified"):
                vlines.append(f"- 另有 {vmeta['unverified']} 条判断找不到可挂的验证时点，"
                              "未排期（不硬凑日期）")
            sections.append(("验证清单（何时看什么才算对错）", vlines))
        elif vmeta:
            sections.append(("验证清单（何时看什么才算对错）",
                             [f"- 未产出验证点：{vmeta.get('note') or '无可用财务日历'}"]))

        # 工具席：事件研究 / 情景权重（0 token，算出来的；没产出就写清原因）
        # 标题用内容名而不是角色名（#112 问题 5）：读者关心的是「看到什么」。
        tool_es = context.get("event_study") or {}
        if tool_es:
            sections.append(("分篮子超额", _event_study_lines(tool_es)))
        tool_sc = context.get("scenario") or {}
        if tool_sc:
            sections.append(("情景合成与敏感性", _scenario_lines(tool_sc)))

        sections += [
            ("裁决", [f"- 判定：**{DECISION_TO_READABLE.get(decision, decision)}**"
                      f"（引擎口径 `{decision}`）",
                      f"- Supervisor：{judge.get('name') or '—'}"
                      + (f"，模型：{judge.get('model')}" if judge.get("model") else ""),
                      "- 收敛：是" if judge.get("converged") else "- 收敛：否"]),
            ("裁决原文", [(judge_text or "（无）").replace("\n", " ")]),
            ("预算", [f"- 字数：{panel.get('chars_used')}",
                      f"- 估算 token：{panel.get('tokens_used')}",
                      f"- 停止原因：{panel.get('stopped_reason') or '—'}"]),
        ]

        usage = context.get("usage") or panel.get("usage") or {}
        if usage:
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            cached = int(usage.get("cached_tokens") or 0)
            miss = int(usage.get("cache_miss_tokens") or max(prompt_tokens - cached, 0))
            done = int(usage.get("completion_tokens") or 0)
            rate = f"{cached / prompt_tokens:.0%}" if prompt_tokens else "—"
            lines = [f"- 输入 token：{prompt_tokens}（缓存命中 {cached} / 未命中 {miss}，"
                     f"命中率 {rate}）",
                     f"- 输出 token：{done}",
                     "- 口径：前缀缓存由服务端做（DeepSeek 自动、Anthropic 需 cache_control）；"
                     "这里只统计回包 usage 里带命中字段的调用"]
            if not prompt_tokens:
                lines = ["- 端点没回 usage（或回包里没有 token 字段），无法核对缓存命中率"]
            sections.append(("缓存与用量（前缀缓存）", lines))

        # 多场 debate：每场一行结论，再交给经理汇总
        debates = panel.get("debates") or []
        if len(debates) > 1:
            lines = []
            for item in debates:
                head = str(item.get("judge") or "").replace("\n", " ").strip()
                lines.append(
                    f"- **{item.get('name')}**｜{item.get('seats')}｜"
                    f"{item.get('rounds')} 轮 / {item.get('speeches')} 条发言｜"
                    f"decision={item.get('decision')}"
                    + (f"｜{head[:120]}" if head else ""))
            at = next((i for i, sec in enumerate(sections)
                       if str(sec[0]).startswith("各席发言")), len(sections))
            sections.insert(at, (f"各场 debate（共 {len(debates)} 场）", lines))

        # 消息流程图：Reporter 也拿到 flow trace，报告里列出“谁交给了谁”
        flow = context.get("flow") or {}
        rows = flow.get("rows") or []
        if rows:
            names = {a[0]: str(a[1]).split("\n")[0] for a in (flow.get("actors") or [])}

            def _nm(aid: str) -> str:
                return names.get(aid, aid)

            flow_lines = [
                f"- `{int(row.get('seq') or 0):02d}` {_nm(row.get('src'))} → "
                f"{_nm(row.get('dst'))}：{row.get('label')}"
                for row in rows]
            flow_lines.append(
                f"- 图：`{flow.get('image') or 'flow.jpg'}`（{len(rows)} 条消息）；"
                f"机器可读清单：`flow_trace.json`")
            at = next((i for i, sec in enumerate(sections)
                       if str(sec[0]).startswith("各席发言")), len(sections))
            rds = panel.get("rounds") or flow.get("rounds") or "N"
            sections.insert(at, (f"消息流程图（Debate ⇄ 每个 Worker × {rds} 轮 → "
                                 f"Reporter）", flow_lines))
        return sections


# ───────────────────────────────────────────── 7. 项目（继承 Project）
class DetectivePanelProject(Project):
    name = "detective-panel"
    title = "多席评议裁决"
    description = "框架内检索 → 分析师（数量由配置定）各与 Debate 对话 → 经理（Supervisor）汇总 → 报告"
    audit_project: Optional[str] = None
    default_params = {"topic": "（未给议题）",
                      # 开关必须显式声明（spec/switches.json）：多席评议容易跑满轮次
                      "wrap_up": {"enabled": False},
                      "plan_graph": {"enabled": False}}

    def __init__(self, reporter: Optional[Reporter] = None, instances: int = 1,
                 search_via: str = "search", search_action: str = "search",
                 news_limit: int = 12) -> None:
        self._reporter = reporter or DetectivePanelReporter()
        self._instances = max(1, int(instances))
        self._client: Any = None
        self._searcher = NewsSearcher(via=search_via, action=search_action,
                                      limit=news_limit)
        # 基类的 `roles` 是类属性（`role_specs()` 直接迭代它），不能用方法覆写，
        # 所以这里按实例赋一份列表，好让 `instances` 可配。
        self.roles = (
            [RoleSpec(d["capability"], [d["action"]], d["focus"],
                      instances=self._instances) for d in DETECTIVES]
            + [RoleSpec(NEWS_CAP, [NEWS_ACTION, TRIAGE_ACTION],
                        "新闻官：取数 + 重要性评估（像审计那样给每条新闻打交易重要性分，"
                        "只把过线的送进评议）", instances=1),
               RoleSpec("events", ["scan"],
                        "事件侦察官：爬虫按关键词搜当日新闻 → 事件包 + 未来日历",
                        instances=1),
               RoleSpec("handoff", ["pack", "ledger"],
                        "Handoff：送审件打包（截断/限额）+ 送审台账",
                        instances=1),
               RoleSpec(JUDGE["capability"], [JUDGE["action"], "argue", "run"],
                        "Supervisor：经理——接团队派活、往下拆整轮任务，"
                        "汇总研究员观点、与 Debate 质询方辩论、最后签发",
                        instances=1),
               RoleSpec("challenger", ["argue"],
                        "Debate 质询方（红队）：对经理的判断提反例与失效条件", instances=1),
               RoleSpec(AUDIT["capability"], [AUDIT["action"]],
                        "审计/风控：辩论后独立复核经理结论（通过/有条件通过/驳回）",
                        instances=1),
               RoleSpec(VERIFIER["capability"], [VERIFIER["action"]],
                        "验证官：不投票，只把各席的证伪条件排成「何时、看什么、什么阈值」"
                        "（财务日历 + 发言阈值，见 frameworks/verification.py）",
                        instances=1),
               RoleSpec(EVENT_STUDY["capability"], [EVENT_STUDY["action"]],
                        "事件研究官：不投票，只算「事件发生后各篮子怎么走、超额多少」"
                        "（价格与篮子由调用方注入，见 frameworks/event_study.py）",
                        instances=1),
               RoleSpec(SCENARIO["capability"], [SCENARIO["action"]],
                        "情景合成官：不投票，只把「互斥情形 × 概率 × 读法权重」合成成权重表"
                        "（含敏感性，见 frameworks/scenario.py）",
                        instances=1),
               RoleSpec(REPORT_CAP, [REPORT_ACTION],
                        "报告官：把发言与裁决拼成 Markdown", instances=1),
               RoleSpec("debate", ["run"],
                        "评议器（框架提供）：panel 多轮发言 + 裁决", instances=1),
               RoleSpec("roundtable", ["post", "read", "state"],
                        "圆桌台账：DSH 里每个 Agent 各扮一个角色时，靠它互相看见发言"
                        "（post 署名发言 / read 读前文 / state 看谁还没说）", instances=1)]
        )

    def handlers(self) -> Dict[str, Dict[str, Any]]:
        # debate / moderator 由 integrations.debate.register 提供，这里必须排除
        out: Dict[str, Dict[str, Any]] = {
            NEWS_CAP: {NEWS_ACTION: self._news_collect,
                       TRIAGE_ACTION: self._news_triage},
            "events": {"scan": self._events_scan},
            "handoff": {
                "pack": lambda p, c: supervisor_pack(p or {}, c),
                "ledger": lambda p, c: supervisor_ledger(p or {}, c),
            },
            JUDGE["capability"]: {JUDGE["action"]: verdict,
                                  "argue": lambda p, c: speak(MANAGER, p, c),
                                  # 团队经理入口：Supervisor/run 走同一个评议引擎，
                                  # 把一轮拆成分析师的 brief 与经理的 verdict。
                                  "run": lambda p, c: debate_layer.run_action(
                                      "run", p or {}, c, client=self._client)},
            "challenger": {"argue": lambda p, c: speak(CHALLENGER, p, c)},
            AUDIT["capability"]: {AUDIT["action"]: audit_review},
            VERIFIER["capability"]: {VERIFIER["action"]: self._verify},
            EVENT_STUDY["capability"]: {EVENT_STUDY["action"]: self._event_study},
            SCENARIO["capability"]: {SCENARIO["action"]: self._scenario},
            REPORT_CAP: {REPORT_ACTION: self._build},
            "roundtable": {"post": roundtable.post,
                           "read": roundtable.read,
                           "state": roundtable.state},
        }
        for person in DETECTIVES:
            out.setdefault(person["capability"], {})[person["action"]] = (
                lambda p, c, _person=person: speak(_person, p, c))
        return out

    def _news_collect(self, params: Dict[str, Any],
                      ctx: Dict[str, Any]) -> Dict[str, Any]:
        return self._searcher.collect(params or {})

    # —— 新闻评估：像审计那样先给每条新闻打“交易重要性”，只把过线的送进评议
    def _news_triage(self, params: Dict[str, Any],
                     ctx: Dict[str, Any]) -> Dict[str, Any]:
        items = [it for it in (params.get("items") or []) if isinstance(it, dict)]
        limit = max(1, min(int(params.get("limit") or 12), 40))
        floor = float(params.get("min_score") or 6)
        topic = str(params.get("topic") or "").strip()
        base = {"scanned": len(items), "min_score": floor, "limit": limit}
        if not items:
            return {**base, "kept": [], "dropped": 0, "degraded": True,
                    "reason": "上游没抓到新闻，没有可评估的条目"}

        cands = items[:60]

        def _rank_fallback(note: str) -> Dict[str, Any]:
            ranked = sorted(cands, key=lambda it: (-(it.get("score") or 0),
                                                   -(it.get("priority") or 0)))
            kept = [{**it, "importance": it.get("score"),
                     "why": it.get("impact_hint") or "按上游分值排序（未过模型）",
                     "impact": it.get("impact_hint") or "neutral"} for it in ranked[:limit]]
            return {**base, "kept": kept, "dropped": max(0, len(items) - len(kept)),
                    "degraded": True, "reason": note}

        kb = _kb_retrieve({"capability": NEWS_CAP, "name": "新闻研究员",
                           "focus": "新闻重要性评估：挡住噪音，只放行会改仓位/方向的"},
                          {"topic": topic, "assigned_events": cands[:10]})

        def _cand_line(i: int, it: Dict[str, Any]) -> str:
            body = str(it.get("summary") or it.get("text")
                       or it.get("content") or "")[:80]
            ts = str(it.get("published") or it.get("published_at")
                     or it.get("publish_time") or "")
            return (f"[{i}] {str(it.get('title') or '')}｜{it.get('source') or ''}｜"
                    f"{ts}｜{body}")

        prompt = "\n".join([
            f"议题：{topic or '（未给）'}",
            *([kb, ""] if kb else []),
            f"下面是今天抓到的 {len(cands)} 条候选新闻。你是新闻研究员，只回答一件事："
            "哪几条对今天的交易真正重要。",
            "按交易重要性打 0-10 分（10=会直接改变仓位/方向，5=只值得提一句，3=背景噪音），"
            "并写一句为什么（≤30 字，必须说明影响哪个变量：政策/流动性/盈利/风险偏好/供需）。",
            "",
            "候选：",
            *[_cand_line(i, it) for i, it in enumerate(cands, 1)],
            "",
            '只输出 JSON 数组，不要解释：'
            '[{"i": 1, "score": 8, "impact": "bull|bear|neutral", "why": "..."}]',
        ])
        profile = str(params.get("profile") or "detective_fast")
        sys_prompt = "你是新闻研究员，负责把噪音挡在评议之外。"

        def _parse_rows(raw_text: str) -> Any:
            raw = str(raw_text or "").strip()
            if not raw:
                return None
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-zA-Z]*\s*|```$", "", raw).strip()
            m = re.search(r"\[.*\]", raw, re.S)
            try:
                return json.loads(m.group(0) if m else raw)
            except ValueError:
                return None

        res = _ask_llm(profile, sys_prompt, prompt)
        usage = dict(res.get("usage") or {})
        rows = None if res.get("degraded") else _parse_rows(str(res.get("text") or ""))
        if not isinstance(rows, list) or not rows:
            # 快档小模型偶发不吐合法 JSON：升一档（deep）重试一次——省钱优先、质量兜底
            retry = _ask_llm("detective_deep", sys_prompt, prompt)
            got = retry.get("usage") or {}
            for key in ("prompt", "completion", "total", "cached", "reasoning"):
                usage[key] = int(usage.get(key) or 0) + int(got.get(key) or 0)
            if got:
                usage["model"] = got.get("model") or usage.get("model") or ""
            if not retry.get("degraded"):
                res = retry
                rows = _parse_rows(str(retry.get("text") or ""))
        text = str(res.get("text") or "")
        if res.get("degraded") or not text.strip():
            return _rank_fallback(str(res.get("reason") or "模型未配置，按上游分值兜底"))
        if not isinstance(rows, list) or not rows:
            return _rank_fallback("模型回的不是合法 JSON（快档/深档都试过），按上游分值兜底")

        scored: List[Dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                idx = int(row.get("i"))
                score = float(row.get("score"))
            except (TypeError, ValueError):
                continue
            if not 1 <= idx <= len(cands):
                continue
            item = cands[idx - 1]
            impact = str(row.get("impact") or "").strip().lower()
            if impact not in ("bull", "bear", "neutral"):
                impact = next((w for w in ("bull", "bear", "neutral") if w in impact), "neutral")
            scored.append({**item, "importance": round(score, 1),
                           "why": str(row.get("why") or "")[:120],
                           "impact": impact})
        if not scored:
            return _rank_fallback("模型评分对不上候选序号，按上游分值兜底")

        scored.sort(key=lambda it: -float(it.get("importance") or 0))
        kept = [it for it in scored if float(it.get("importance") or 0) >= floor][:limit]
        return {**base, "kept": kept, "dropped": max(0, len(items) - len(kept)),
                "degraded": False, "reason": "", "usage": usage or (res.get("usage") or {})}

    def _events_scan(self, params: Dict[str, Any],
                     ctx: Dict[str, Any]) -> Dict[str, Any]:
        """事件侦察官：爬虫搜指定日期的新闻，再交 EventOfficer 补未来日历。"""
        params = params or {}
        keywords = params.get("keywords") or []
        if isinstance(keywords, str):
            keywords = [x for x in re.split(r"[,，、;；\s]+", keywords) if x]
        scout = EventScout(day=params.get("date"), keywords=keywords,
                           use_llm=str(params.get("llm") or "auto"))
        out = scout.scan(horizon_days=int(params.get("horizon_days") or 5),
                         pages=int(params.get("pages") or 2))
        out["calendar"] = scout.as_calendar(out)
        return out

    def _verify(self, params: Dict[str, Any],
                ctx: Dict[str, Any]) -> Dict[str, Any]:
        """验证官：把发言里的证伪条件排到财务日历上；不投票、不改裁决。

        只吃**财报类**事件（source 为数据源或窗口规则，或条目自带 symbols）。
        机制类日历（期权到期、指数再平衡）不是验证点，硬挂上去会得到一个
        看着精确、实际无关的日期——那比不排更糟。
        """
        from multi_agent.frameworks import tool_roles
        from multi_agent.frameworks.verification import Verifier

        evidence = params.get("evidence") or {}
        panel = params.get("panel") or {}
        pool: List[Dict[str, Any]] = []
        for item in (evidence.get("earnings") or []) + (evidence.get("calendar") or []):
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or "")
            if item.get("symbols") or src in ("nasdaq", "baidu", "cninfo", "window-rule"):
                pool.append(item)
        verifier = Verifier(today=params.get("today") or None, events=pool)
        out = verifier.run(list(params.get("transcript")
                                or panel.get("transcript") or []),
                           str((panel.get("judge") or {}).get("text") or ""))
        # 与另两个工具席同一口径：这条结论走哪条路、会不会烧 token，写进结果
        out["name"] = VERIFIER["name"]
        out["llm"] = tool_roles.llm_enabled(VERIFIER["capability"])
        out["path"] = tool_roles.role(VERIFIER["capability"]).get("path")
        return out

    # —— 事件研究官：算分篮子超额。价格由调用方注入，本角色不取数、不联网
    def _event_study(self, params: Dict[str, Any],
                     ctx: Dict[str, Any]) -> Dict[str, Any]:
        """事件研究官：**不投票**，只算事件窗里的收益与超额。

        缺价格、缺篮子、缺事件日一律 `degraded` 并写清缺什么：
        **不许拿今天顶替事件日**，那是事后看图，不是事件研究。
        """
        from multi_agent.frameworks import tool_roles
        from multi_agent.frameworks.event_study import EventStudy

        evidence = params.get("evidence") or {}
        prices = params.get("prices") or evidence.get("prices") or {}
        baskets = params.get("baskets") or evidence.get("baskets") or {}
        event_day = params.get("event_day") or evidence.get("event_day")
        base = {"name": EVENT_STUDY["name"],
                "llm": tool_roles.llm_enabled(EVENT_STUDY["capability"]),
                "path": tool_roles.role(EVENT_STUDY["capability"]).get("path"),
                "max_baskets": _event_study_max_baskets()}
        if not prices:
            return {**base, "ok": False, "degraded": True,
                    "reason": "没有价格数据：事件研究要由调用方注入 prices（DataHub/CSV），"
                              "本角色不取数、不联网"}
        if not baskets:
            return {**base, "ok": False, "degraded": True,
                    "reason": "没有篮子定义：需要 {篮子名: [symbol...]} 或 "
                              "{篮子名: {symbols:[...], weights:[...]}}"}
        if not event_day:
            return {**base, "ok": False, "degraded": True,
                    "reason": "没有 event_day：事件研究必须有事件日，不许用今天顶替"}

        study = EventStudy(prices, benchmark=params.get("benchmark"),
                           windows=params.get("windows"),
                           history_events=params.get("history_events"),
                           base=str(params.get("base") or "prev"),
                           factors=params.get("factors"))
        out = study.run(event_day, baskets, decompose=bool(params.get("decompose")))
        return {**base, "degraded": False, **out}

    # —— 情景合成官：情形概率 × 读法权重 → 合成 + 敏感性（+ 起点对比）
    def _scenario(self, params: Dict[str, Any],
                  ctx: Dict[str, Any]) -> Dict[str, Any]:
        """情景合成官：**不投票**，只把互斥情形合成成一张权重表。

        概率不合计 100%、权重不合计 100%、情形少于两个 —— 都照算并**把问题写在
        `problems` 里**，同时置 `degraded`；不假装算出了一个干净结果。
        """
        from multi_agent.frameworks import tool_roles
        from multi_agent.frameworks.scenario import ScenarioBook

        evidence = params.get("evidence") or {}
        rows = params.get("scenarios") or evidence.get("scenarios") or []
        base = {"name": SCENARIO["name"],
                "llm": tool_roles.llm_enabled(SCENARIO["capability"]),
                "path": tool_roles.role(SCENARIO["capability"]).get("path")}
        if not rows:
            return {**base, "ok": False, "degraded": True,
                    "reason": "没有情形：需要 [{id, label, prob, weights:{读法: 权重}}...]，"
                              "至少两个互斥情形"}

        book = ScenarioBook(rows, readings=params.get("readings"))
        compose = book.compose()
        # 注意 `delta=0` 是合法入参（不挪概率），不能被 `or 0.1` 吞掉
        delta = params.get("delta")
        delta = 0.1 if delta is None else float(delta)
        out: Dict[str, Any] = {**base, "degraded": False,
                               "scenarios": compose.get("scenarios") or [],
                               "readings": list(book.readings),
                               "compose": compose,
                               "sensitivity": book.sensitivity(delta)}
        if params.get("before"):
            out["compare"] = book.compare(params["before"])
        problems = compose.get("problems") or []
        if problems:
            out.update({"ok": False, "degraded": True, "reason": "；".join(problems)})
        return out

    def _build(self, params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        md = self._reporter.build({
            "title": self.title,
            "subject": params.get("topic") or "",
            "topic": params.get("topic") or "",
            "panel": params.get("panel") or {},
            "evidence": params.get("evidence") or {},
            "triage": params.get("triage") or {},
            # 消息传递图（谁把什么交给了谁）随面板一起交给 Reporter，
            # 报告里必须有一节，而不是只在 JPG 里
            "flow": params.get("flow") or {},
            # 缓存用量：trade_agent 汇总后传进来，Reporter 用它算命中率
            "usage": params.get("usage") or (params.get("panel") or {}).get("usage") or {},
            #: 验证官的「何时看什么才算对错」：sections() 一直在读它
            # （`context.get("verifications") or panel.get(...)`），但 run_once 路径下
            # 这一节从来没渲染过 —— 数据就在这个白名单里被丢掉（#106）
            "verifications": params.get("verifications") or {},
            # 工具席结果：事件研究 / 情景权重。报告里必须有一节，不能只留在 stdout
            "event_study": params.get("event_study") or {},
            "scenario": params.get("scenario") or {},
        })
        return {"markdown": md, "chars": len(md)}

    def register(self, runtime: Any) -> None:
        super().register(runtime)
        self._client = getattr(runtime, "client", None)
        self._searcher.client = self._client
        from multi_agent.integrations.debate import register as register_debate
        register_debate(runtime, client=self._client)

    def reporter(self) -> Optional[Reporter]:
        return self._reporter


# ───────────────────────────────────────────── 8. 席位清单（DSH/流水线复用）
def participants(with_debaters: bool = False) -> List[Dict[str, Any]]:
    """panel 的 `participants[]`：默认只分析师（人数由配置定），顺序即发言顺序。

    `with_debaters=True` 才把 4 位正/反辩手加进来；默认口径与
    `trade_agent.py` 一致（views_then_debate：分析师 → Supervisor → Debate）。
    注意 engine 的 `debate.max_participants` 默认是 6，4 位辩手 + 4 位分析师
    的 8 席不能再一次性提交给 `debate/run`。
    """
    people = [d for d in DETECTIVES
              if with_debaters or d.get("side") == "ANALYST"]
    return [{"capability": d["capability"], "action": d["action"],
             "name": d["name"], "role": d["side"]} for d in people]


def judge_target() -> Dict[str, Any]:
    return {"capability": JUDGE["capability"], "action": JUDGE["action"],
            "name": JUDGE["name"]}


def load_evidence(path: Optional[str] = None) -> Dict[str, Any]:
    """读证据包；默认用 `cases/guochanghui.demo.json`（全为占位，跑前必须填）。"""
    target = path or os.environ.get("PANEL_EVIDENCE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "cases", "guochanghui.demo.json")
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def panel_params(topic: str, evidence: Dict[str, Any], max_rounds: int = 3,
                 judge_every_round: bool = False,
                 models: Optional[Dict[str, str]] = None,
                 with_debaters: bool = False) -> Dict[str, Any]:
    """直接喂给 `debate/run` 的参数（DSH 侧 MCP tool 调的就是这一份）。

    · 默认只派配置里的分析师（当前 4 位）；`with_debaters=True` 才加 4 位辩手。
      4 位分析师 × 3 轮 = 12 条发言，engine 上限 24，participants 上限 6。
    · `judge_every_round=False`：只在最后一轮裁一次，省掉中间 2 次裁决调用。
    · `models`：按 capability 覆盖档位（DSH 可以用它指定谁用思考模式）。
    """
    ctx: Dict[str, Any] = {"evidence": evidence,
                           "evidence_note": "占位字段必须先补真实数据，否则结论不作数"}
    if models:
        ctx["models"] = models
    return {
        "topic": topic,
        "participants": participants(with_debaters=with_debaters),
        "judge": judge_target(),
        "max_rounds": int(max_rounds),
        "judge_every_round": bool(judge_every_round),
        "stop_on_consensus": True,
        "context": ctx,
    }


def install(registry: Any = None, instances: int = 1,
            search_via: str = "search", search_action: str = "search",
            news_limit: int = 12) -> DetectivePanelProject:
    reg = registry if registry is not None else REGISTRY
    project = DetectivePanelProject(instances=instances, search_via=search_via,
                                    search_action=search_action, news_limit=news_limit)
    reg.register(project, replace=True)
    return project
