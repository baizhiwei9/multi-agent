"""验证官：把「结论」翻译成「什么时候、看什么、什么阈值算对/错」。

它**不投票**——这是设计约束，不是实现细节
------------------------------------------
验证官一旦坐进辩论席，模型会倾向于「我既然排了 1 月底的验证点，总得说个方向」，
于是从排期滑向预测，和 bull/bear 的立场混在一起。所以它是独立一步：
读各席发言与财务日历，只输出 ``verifications[]``，交给裁决与报告消费。

两步流水线
----------
1. **证据分级**：每条发言里的「证伪条件 / 阈值 / 验证」句子先被抽出来，
   标成 ``claim``（谁说的、指标是什么、阈值是多少），不改变原意。
2. **排期**：拿财务日历（财报披露日 + 季节窗口）给每个 claim 找最近的验证时点。
   找不到就进 ``unverified[]``，**不硬凑日期**。

输出字段
--------
``{date, metric, threshold, source, verify, from_which_claim, market, kind, event}``
``kind`` 为 ``fact``（数据源给的确定披露日）或 ``window``（季节性窗口，日期待定）。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence

#: 句子级线索词：命中即认为这句在讲「怎么才算被推翻 / 到什么点验证」
_CLAIM_WORDS = ("证伪", "阈值", "验证", "失效", "确认", "触发", "跌破", "站上",
                "下修", "上修", "超预期", "不及预期")
#: 指标词 → 归一化指标名
_METRICS = (
    ("capex", ("capex", "资本开支", "资本支出")),
    ("revenue", ("营收", "收入", "revenue")),
    ("margin", ("毛利率", "margin", "利润率")),
    ("eps", ("eps", "每股收益", "净利润")),
    ("guidance", ("指引", "guidance", "展望")),
    ("price", ("点位", "收盘", "跌破", "站上")),
)
#: 只认这些来源的事件是「财报日历」；机制类日历（期权到期/指数再平衡）不是验证点
_EARNINGS_SOURCES = ("nasdaq", "baidu", "cninfo", "window-rule")

_THRESHOLD_RE = re.compile(
    r"([<>≤≥]?\s*\d[\d,.]*\s*(?:万亿|亿|万|%|美元|元|点))")
_SENT_SPLIT = re.compile(r"[。；;！!\n]+")


def split_sentences(text: str) -> List[str]:
    """把一段发言切成句子（中英文标点都认），去掉空句。"""
    return [s.strip() for s in _SENT_SPLIT.split(str(text or "")) if s.strip()]


def metric_of(text: str) -> str:
    """从一句话里认出指标名；认不出返回空串（不猜）。"""
    low = str(text or "").lower()
    for name, keys in _METRICS:
        if any(k in low for k in keys):
            return name
    return ""


def extract_claims(text: str, speaker: str = "") -> List[Dict[str, Any]]:
    """从发言里抽「可验证的句子」：带线索词且有阈值/指标。

    Returns:
        ``[{speaker, claim, metric, threshold}]``；阈值可能为空（指标型验证）。
    """
    out: List[Dict[str, Any]] = []
    for sent in split_sentences(text):
        if not any(w in sent for w in _CLAIM_WORDS):
            continue
        metric = metric_of(sent)
        hits = _THRESHOLD_RE.findall(sent)
        if not metric and not hits:
            continue
        out.append({
            "speaker": str(speaker or ""),
            "claim": sent[:160],
            "metric": metric,
            "threshold": "、".join(h.strip() for h in hits[:2]),
        })
    return out


class Verifier:
    """验证官：claim × 财务日历 → 验证点清单。"""

    name = "verifier"

    def __init__(self, today: Any = None, events: Optional[Sequence[Dict[str, Any]]] = None,
                 llm: Optional[Callable[..., Dict[str, Any]]] = None,
                 limit: int = 12) -> None:
        """
        Args:
            today: 基准日；None 用当天。
            events: 财务日历事件（``EarningsCalendar.scan()["events"]`` 或证据包 calendar）。
            llm: 可选模型回调 ``llm(prompt) -> {"text": ...}``；不给就只走规则路。
            limit: 最多输出多少条验证点。
        """
        self.today = _day(today) if today else date.today()
        self.events = [e for e in (events or []) if isinstance(e, dict)]
        self.llm = llm
        self.limit = max(1, int(limit))

    # ── 排期：给一个 claim 找最近的验证时点
    def _slot(self, claim: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        metric = claim.get("metric") or ""
        text = str(claim.get("claim") or "")
        best: Optional[Tuple] = None
        for ev in self.events:
            day = _day_or_none(ev.get("date"))
            if day is None or day < self.today:
                continue
            source = str(ev.get("source") or "")
            symbols = [str(s).upper() for s in (ev.get("symbols") or [])]
            # 只认财报类事件：机制类日历（期权到期/再平衡）不是验证点，
            # 硬挂上去会得到一个看着精确、实际无关的日期。
            if not symbols and source not in _EARNINGS_SOURCES:
                continue
            market = str(ev.get("market") or "").upper()
            hit_symbol = any(s and s in text.upper() for s in symbols)
            # 指标与事件的匹配：capex/guidance 优先挂云厂商与英伟达；
            # 其他指标只在同市场里找最近的财报事件（不跨市场硬挂）
            if metric in ("capex", "guidance") and not hit_symbol:
                if not any(s in ("MSFT", "GOOGL", "AMZN", "META", "NVDA") for s in symbols):
                    continue
            score = (0 if hit_symbol else 1, day)
            if best is None or score < best[0]:
                best = (score, ev)
        return best[1] if best else None

    def _model_claims(self, text: str, speaker: str) -> List[Dict[str, Any]]:
        """可选的模型补充路：只让它补「指标 + 阈值 + 时点」，不判断方向。"""
        if self.llm is None or not str(text or "").strip():
            return []
        ask = (
            "从下面这段发言里找出可验证的判断，只输出 JSON 数组，不要解释。"
            "每条给 claim（原句摘要）、metric（capex/revenue/margin/eps/guidance/price 之一）、"
            "threshold（数字+单位，没有就空串）、horizon_days（多少天后验证，整数）。\n"
            f"发言（{speaker}）：{text[:2000]}"
        )
        try:
            res = self.llm(ask)
        except Exception:                            # noqa: BLE001 — 模型路失败不影响规则路
            return []
        raw = str((res or {}).get("text") or "")
        m = re.search(r"\[.*\]", raw, re.S)
        if not m:
            return []
        try:
            rows = __import__("json").loads(m.group(0))
        except ValueError:
            return []
        out: List[Dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            days = row.get("horizon_days")
            try:
                horizon = int(days) if days not in (None, "") else None
            except (TypeError, ValueError):
                horizon = None
            out.append({"speaker": speaker, "claim": str(row.get("claim") or "")[:160],
                        "metric": str(row.get("metric") or "")[:20],
                        "threshold": str(row.get("threshold") or "")[:40],
                        "horizon_days": horizon})
        return out

    def run(self, transcript: Sequence[Dict[str, Any]] = (),
            judge_text: str = "") -> Dict[str, Any]:
        """产出 ``{verifications, unverified, meta}``。

        Args:
            transcript: 各席发言 ``[{speaker, text, round}]``。
            judge_text: 裁决正文（它的「证伪触发」行最该被排期）。
        """
        claims: List[Dict[str, Any]] = []
        for item in transcript or []:
            if not isinstance(item, dict):
                continue
            speaker = str(item.get("speaker") or "")
            text = str(item.get("text") or "")
            claims.extend(extract_claims(text, speaker))
            if self.llm is not None:
                claims.extend(self._model_claims(text, speaker))
        if judge_text:
            claims.extend(extract_claims(judge_text, "裁决"))

        verifications: List[Dict[str, Any]] = []
        unverified: List[Dict[str, Any]] = []
        seen = set()
        for claim in claims:
            ev = self._slot(claim)
            if ev is None:
                # 有明确 horizon 的 claim 可以退到「today + N 天」，并标 window
                days = claim.get("horizon_days")
                if isinstance(days, int) and days > 0:
                    day = self.today + timedelta(days=days)
                    item = {
                        "date": day.isoformat(), "metric": claim.get("metric") or "",
                        "threshold": claim.get("threshold") or "",
                        "source": "claim-horizon", "verify": "按发言给出的验证期限推算，需用当日实际数据核对",
                        "from_which_claim": claim.get("claim") or "",
                        "market": "", "kind": "window", "event": "按发言期限推算的验证点",
                    }
                else:
                    unverified.append({
                        "from_which_claim": claim.get("claim") or "",
                        "metric": claim.get("metric") or "",
                        "reason": "财务日历里没有可挂的披露日（既非财报窗口，也没给验证期限）",
                    })
                    continue
            else:
                item = {
                    "date": str(ev.get("date") or "")[:10],
                    "metric": claim.get("metric") or "",
                    "threshold": claim.get("threshold") or "",
                    "source": str(ev.get("source") or ""),
                    "verify": str(ev.get("verify") or ""),
                    "from_which_claim": claim.get("claim") or "",
                    "market": str(ev.get("market") or ""),
                    "kind": str(ev.get("kind") or "fact"),
                    "event": str(ev.get("event") or "")[:120],
                }
            key = (item["date"], item["metric"], item["threshold"])
            if key in seen:
                continue
            seen.add(key)
            verifications.append(item)

        verifications.sort(key=lambda x: (x.get("date") or "", x.get("metric") or ""))
        verifications = verifications[: self.limit]
        if verifications:
            source_note = ("事实路：数据源披露日；窗口路：季节性区间，具体日期以公告为准")
        else:
            source_note = "没有可排期的验证点：发言里没有证伪条件，或财务日历为空"
        return {
            "verifications": verifications,
            "unverified": unverified[: self.limit],
            "meta": {
                "today": self.today.isoformat(),
                "claims": len(claims),
                "verifications": len(verifications),
                "unverified": len(unverified),
                "events": len(self.events),
                "note": source_note,
            },
        }


def _day(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _day_or_none(value: Any) -> Optional[date]:
    try:
        return _day(value)
    except (ValueError, TypeError):
        return None