"""as_of：把"截止日"收成一处，能在建 run 时校验、在步骤里注入、在取数时钳制。

为什么需要这一层
----------------
回测/历史复盘最贵的错误不是算错，而是**看见未来**：取数函数各自调
`datetime.now()`，`as_of` 只写在信封 meta 里，于是 2026-11-27 的复盘会把
之后几周的行情算进去，结论全部作废，而且从结果上看不出任何异常。

以前这套仓库里 as_of 是"各接口零散带一点"：`market_data.equity_fundamental`
认 asof、`equity_technical` 不认（传了也会被 `**_` 吞掉），`memory.settle`
拒绝回填、`coordinator` 完全不注入。同一份 as_of 在四处的含义不同。

这里给三个动作：
· `parse`  —— 严格解析（建 run 时用，格式错就拒绝，不留到运行期）；
· `bind`   —— 从运行参数里取 as_of，缺了要不要报错由流水线声明；
· `clamp`  —— 取数时把"截止日"限制在 as_of 与今天之间，晚于今天一律按今天。

配套的编排侧约定（见 `pipelines.py` 字段说明）：
· 流水线声明 `"as_of": "required"` → 建 run 时缺 as_of 直接拒绝；
· 步骤声明 `"as_of": True` → 协调者把 run 级 as_of 注入该步 `params["as_of"]`
  （步骤自己显式给了就用步骤的，但仍校验格式）；
· 参数模板里可以直接写 `${as_of}`（来自 run 上下文顶层）。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: 认的日期形态：2026-11-27 / 20261127 / 2026/11/27 / 2026-11-27T15:00:00 / 带空格时间
_DATE_RE = re.compile(r"^\s*(\d{4})[-/]?(\d{2})[-/]?(\d{2})(?:[T ].*)?\s*$")


def today() -> str:
    """系统本地日期（本地口径，不用 UTC —— 收盘日在本地算）。"""
    return datetime.now().strftime("%Y-%m-%d")


def normalize(value: Any) -> Optional[str]:
    """宽松归一：认 date/datetime 与几种字符串形态；认不出返回 None（不抛）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if not text:
        return None
    m = _DATE_RE.match(text)
    if not m:
        return None
    y, mo, d = (int(g) for g in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:          # 2026-02-30 这类"形似"的日期：认不出就是认不出
        return None


def parse(value: Any, *, field: str = "as_of") -> str:
    """严格解析：认不出就抛 ValueError（建 run 时用，格式错不能留到运行期）。"""
    out = normalize(value)
    if not out:
        raise ValueError(f"{field} 不是合法日期：{value!r}（要 YYYY-MM-DD / YYYYMMDD / date）")
    return out


def end_ymd(value: Any = None) -> str:
    """取数用的 `YYYYMMDD` 口径；认不出按今天（调用方已保证解析过的场景）。"""
    out = normalize(value)
    return (out or today()).replace("-", "")


def clamp(value: Any = None, ceiling: Any = None) -> str:
    """把 as_of 钳在 `ceiling`（默认今天）之内，返回 `YYYY-MM-DD`。

    晚于今天一律按今天：历史复盘不该拿到"明天"的行情；回测里把 as_of 写成
    未来日期属于配置错误，这里降级为今天而不是抛错（抛错会让整条流水线
    因为一个日期笔误死掉，而"按今天算"至少不会污染历史）。
    """
    asof = normalize(value) or today()
    top = normalize(ceiling) or today()
    return min(asof, top)


def is_future(value: Any) -> bool:
    """as_of 是否晚于今天（回测里通常意味着配置写错）。"""
    asof = normalize(value)
    return bool(asof) and asof > today()


def bind(params: Optional[Dict[str, Any]], *, require: bool = False,
         key: str = "as_of") -> Tuple[Optional[str], List[str]]:
    """从运行参数里取并校验 as_of。

    返回 `(as_of, findings)`：
    · 没给且 `require=False` → `(None, [])`，表示"这次不用截止日"；
    · 没给且 `require=True` → 抛 `ValueError`；
    · 给了但非法 → 抛 `ValueError`（格式错是配置错，不静默吞）；
    · 给了且晚于今天 → 钳到今天，并留一条 finding 说明（不吞掉这个异常）。
    """
    raw = (params or {}).get(key)
    if raw in (None, ""):
        if require:
            raise ValueError(f"该流水线要求 {key}（YYYY-MM-DD），运行参数里没有")
        return None, []
    asof = parse(raw, field=key)
    findings: List[str] = []
    if is_future(asof):
        findings.append(f"{key}={asof} 晚于今天 {today()}：已按今天钳制（回测口径请核实）")
        asof = today()
    return asof, findings