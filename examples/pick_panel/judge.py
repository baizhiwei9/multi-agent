#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""judge —— 逐票「能不能买」的规则判定（纯程序，不调模型）。

为什么单独一层
--------------
选股席只回答「我的口径下哪几只最好」；「能不能买」必须由**可核对的规则**回答：
结构有没有确认、样本够不够、估值是否离谱、数据日是否一致、闸门开没开。
五个维度各判一次，任何一项不过就落到「不能买」，缺数据落到「等确认」——
**不因为「几席没选出重合」就判不能买**（那是把选股席当择时席用）。

字段来源（各席 evidence），有就用、没有就标 unknown：
  chan_pos / chan_buy / tags    → 结构（技术）
  org_num / inst_count / orgs   → 卖方覆盖家数（研报数量，不是财务数据）
  pe_ttm / forward_pe / peg     → 估值（PE/PEG，分母来自卖方一致预期）
  as_of（席级）                  → 数据日
  stance（择时席）               → 闸门（技术择时）

能力边界（2026-11-30 核实）
--------------------------
本仓与 DataHub **都没有财报接口**（fina_indicator / income / balancesheet /
cashflow 全无）。各席的 PEG 与增速来自 TuShare `report_rc`（机构盈利预测）或
东财 F10 一致预期。所以这里的「样本」「估值」是**卖方预期与估值的字段**，
不是三表分析：没有毛利率、现金流、ROE、行业景气、订单与竞争格局这类判据。
写报告时不许把它们说成「基本面分析」。
"""
from __future__ import annotations

import re as _re

_n_re = _re.compile(r"\d{4}-\d{2}-\d{2}")
BUY_TAGS = ("三买", "二买", "一买", "买点", "SMC", "VWAP上", "中枢上")
STALE_BUY_DAYS = 90
THIN_SAMPLE = 5
RICH_PE_TTM = 80.0
RICH_FWD_PE = 100.0
LOW_BASE_GROWTH = 200.0


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _days_since(date_str: str) -> int | None:
    import datetime as _d
    m = _n_re.search(str(date_str or ""))
    if not m:
        return None
    try:
        return (_d.date.today() - _d.date.fromisoformat(m.group(0))).days
    except ValueError:
        return None


def _structure(ev: dict) -> tuple:
    tags = [str(t) for t in (ev.get("tags") or [])]
    chan_pos = str(ev.get("chan_pos") or ev.get("chan") or "")
    chan_buy = str(ev.get("chan_buy") or "")
    if chan_pos and "跌破中枢" in chan_pos:
        has_buy = any(t in chan_buy for t in BUY_TAGS)
        if not has_buy:
            return False, "跌破中枢且无买点（%s）" % chan_pos
        age = _days_since(chan_buy)
        if age is not None and age > STALE_BUY_DAYS:
            return False, "跌破中枢，买点在 %d 天前（>%d）" % (age, STALE_BUY_DAYS)
        return True, "跌破中枢但 %s 天前有买点" % (age if age is not None else "?")
    if any(t in "%s%s%s" % (chan_pos, chan_buy, "".join(tags)) for t in BUY_TAGS):
        return True, "有结构确认（%s%s）" % (chan_pos, chan_buy or "、".join(tags))
    if ev.get("hit"):
        hit = str(ev.get("hit"))
        if "无" not in hit:
            return True, "命中 %s" % hit
    return None, "无结构字段，不可判定"


def _sample(ev: dict) -> tuple:
    n = _num(ev.get("org_num")) or _num(ev.get("inst_count")) or _num(ev.get("orgs"))
    if n is None:
        return None, "无覆盖家数"
    if n < THIN_SAMPLE:
        return False, "研报覆盖仅 %d 家（<%d）" % (int(n), THIN_SAMPLE)
    return True, "覆盖 %d 家" % int(n)


FIN_INDUSTRIES = ("银行", "保险", "证券", "多元金融")
MIN_ROE_ANN = 8.0          # 年化 ROE 下限（%）
MIN_OCF_TO_NP = 0.5        # 经营现金流 / 净利润 下限
MAX_DEBT_RATIO_HARD = 85.0  # 排雷口径：只拦极高杠杆（非金融）


def _fundamental(ev: dict) -> tuple:
    """财报只做「排雷」，不做好坏排序。

    为什么降级（2026-11-30，用户反例）：光模块 60 日腰斩（新易盛 −44.6%、光迅 −50.5%），
    但财报是 营收 +178% / 净利 +212% / ROE 44%（中际旭创）——存量质量解释不了边际定价。
    所以这里只拦三类「账已经坏掉」的极端项，其余一律放行并附带数值供人看：

      亏损（净利润 ≤ 0） · 年报经营现金流为负 · 资产负债率 >85%（金融除外）

    ROE、毛利率、OCF/净利 0~1 之间、负债 70~85 一律**不否决**：
    扩张期公司现金流为负、ROE 阶段性偏低都是常态，用它们否决会误杀真在扩张的公司。
    """
    f = ev.get("fund") if isinstance(ev.get("fund"), dict) else None
    if not f:
        return None, "未取到财报"
    period = str(f.get("report_period") or "")
    np_ = _num(f.get("np"))
    ocf = _num(f.get("ocf"))
    ocf_np = _num(f.get("ocf_to_np_annual"))
    debt = _num(f.get("debt_ratio"))
    roe = _num(f.get("roe"))
    industry = str(ev.get("industry") or "")

    fails = []
    if np_ is not None and np_ <= 0:
        fails.append("净利润为负（%s）" % period)
    if ocf_np is not None and ocf_np < 0:
        # 只用年报比值判号：当期累计 OCF 为负多半是季节性回款（实测豪鹏、厦门钨业被误杀）
        fails.append("年报经营现金流为负（OCF/净利 %.2f）" % ocf_np)
    if (debt is not None and debt > MAX_DEBT_RATIO_HARD
            and not any(k in industry for k in FIN_INDUSTRIES)):
        fails.append("资产负债率 %.0f%%（>%.0f%%）" % (debt, MAX_DEBT_RATIO_HARD))
    if fails:
        return False, "；".join(fails)
    return True, "排雷通过（期%s，ROE %s、OCF/净利 %s、负债 %s%%）" % (
        period, roe if roe is not None else "-",
        ocf_np if ocf_np is not None else "-",
        debt if debt is not None else "-")


def _valuation_pct(ev: dict) -> tuple:
    """估值分位：只出提示，**永不否决**（分位高≠不能买，成长股可长期停留高分位）。"""
    v = ev.get("val") if isinstance(ev.get("val"), dict) else None
    if not v:
        return None, "无估值分位"
    pp, pe = _num(v.get("pe_pct5y")), _num(v.get("pe_ttm"))
    if pp is None or pe is None:
        return None, "无 PE 分位"
    tag = "偏贵" if pp >= 80 else ("偏便宜" if pp <= 30 else "中性")
    return None, "PE %.1f 处近5年 %.0f%% 分位（%s）" % (pe, pp, tag)


def _valuation(ev: dict) -> tuple:
    pe_ttm = _num(ev.get("pe_ttm"))
    fwd = _num(ev.get("forward_pe")) or _num(ev.get("pe27E"))
    growth = _num(ev.get("eps_growth_next")) or _num(ev.get("growth_2027")) or _num(ev.get("g27"))
    if fwd is not None and fwd > RICH_FWD_PE:
        if growth is not None and growth > LOW_BASE_GROWTH:
            return None, "前瞻 PE %.0f 但增速 %.0f%%（低基数，需核）" % (fwd, growth)
        return False, "前瞻 PE %.0f（>%.0f）" % (fwd, RICH_FWD_PE)
    if pe_ttm is not None and pe_ttm > RICH_PE_TTM:
        if growth is not None and growth > LOW_BASE_GROWTH:
            return None, "PE(TTM) %.0f 但增速 %.0f%%（低基数，需核）" % (pe_ttm, growth)
        return False, "PE(TTM) %.0f（>%.0f）" % (pe_ttm, RICH_PE_TTM)
    if fwd is not None or pe_ttm is not None:
        return True, "估值 %.1f" % (fwd if fwd is not None else pe_ttm)
    return None, "无估值字段"


def judge_pick(pick: dict, seat_asof: str, baseline: str, stance: str) -> dict:
    ev = dict(pick.get("evidence") or {})
    checks = {}
    checks["structure"] = _structure(ev)
    checks["sample"] = _sample(ev)
    checks["valuation"] = _valuation(ev)
    checks["fundamental"] = _fundamental(ev)

    stale = bool(seat_asof and baseline and seat_asof != baseline)
    # 数据日不一致 = **判据不齐**（等确认），不是「这票不能买」——那是两个不同结论
    checks["as_of"] = (None if stale else True,
                       ("数据日 %s ≠ 基准 %s，需按基准日重算" % (seat_asof, baseline)) if stale
                       else "数据日 %s" % (seat_asof or "-"))

    direction = str(ev.get("direction") or "long")
    fails = [k for k, (ok, _) in checks.items() if ok is False]
    unknown = [k for k, (ok, _) in checks.items() if ok is None]

    if direction == "short":
        verdict, why = "不能买", "弃选池（看空方向）"
    elif fails:
        verdict, why = "不能买", "、".join(checks[k][1] for k in fails)
    elif unknown:
        verdict, why = "等确认", "缺判据：" + "、".join(checks[k][1] for k in unknown)
    else:
        verdict, why = "可买", "结构/样本/估值/数据日全过"

    gate_note = ""
    if stance and stance != "hold":
        gate_note = "闸门 %s：即使个股结构成立也不能开新仓" % stance
    note = _valuation_pct(ev)[1]
    return {"code": pick.get("code"), "name": pick.get("name"), "verdict": verdict,
            "why": why, "gate": gate_note, "note": note,
            "checks": {k: {"ok": v[0], "detail": v[1]} for k, v in checks.items()}}


def judge_pool(pool: list, seat_asof: dict, baseline: str, stance: str) -> list:
    out = []
    for rec in pool:
        pick = {"code": rec.get("code"), "name": rec.get("name"),
                "evidence": rec.get("evidence_flat") or {}}
        asof = ""
        for ev in rec.get("evidence") or []:
            asof = str(ev.get("as_of") or asof)
            pick["evidence"].update({k: v for k, v in ev.items()
                                     if k not in ("as_of", "seat") and v not in (None, "", [])})
            if ev.get("tags"):
                pick["evidence"].setdefault("tags", []).extend(ev["tags"])
        j = judge_pick(pick, asof, baseline, stance)
        j["seats"] = rec.get("seats") or []
        out.append(j)
    return out