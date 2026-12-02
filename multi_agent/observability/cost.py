"""按模型记账 + 折算花费。

为什么单独一层
--------------
一局讨论会调很多次模型，各档（fast / deep / debate / judge）用的模型不同，
`usage` 是逐次回包里带的，跑完就散了。这里把它按**模型**累计成一份账：

    ledger = UsageLedger()
    ledger.add("研究员·宏观", res["usage"])
    ledger.summary()   # -> {"rows": [...], "total": 0.0123, "missing": [...]}

口径（写清楚，避免夸大）
------------------------
- token 一律用**端点回包里真实的 usage**，不按字符数估算；没回 usage 的调用不计入。
- 金额 = (未命中输入 × input + 命中缓存 × cached_input + 输出 × output) / 1_000_000，
  单价取 `config/llm.json` 的 `pricing.models`（每百万 token 的人民币价，闲时口径）。
- 表里没有的模型按 0 计，并进 `missing`——报告里标「未定价」，不假装算出来了。
- 这是**估算**：不含高峰翻倍、不含重试、不含被截断后重发的那部分。
"""
from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

UNIT_TOKENS = 1_000_000

__all__ = ["UsageLedger", "cost_of", "price_table", "currency", "endpoint_url",
           "endpoint_host", "provider_of", "from_usage", "UNIT_TOKENS"]

#: 端点 host → 价格表 provider 前缀。同一模型名在两家都卖，单价能差几倍，
#: 记账必须按**实际端点**选价；认不出就留空，退回裸模型名的老口径。
_PROVIDER_HOSTS = (("siliconflow", "siliconflow"), ("deepseek", "deepseek"))


def price_table() -> Dict[str, Any]:
    """读 `config/llm.json` 的 `pricing.models`；读不到就空表（不抛异常）。"""
    try:
        from ..integrations import llm as llm_layer
        cfg = llm_layer.load_config()
    except Exception:  # noqa: BLE001 - 记账不该弄崩主流程
        return {}
    table = (cfg.get("pricing") or {}).get("models")
    return table if isinstance(table, dict) else {}


def currency() -> str:
    try:
        from ..integrations import llm as llm_layer
        cfg = llm_layer.load_config()
        return str((cfg.get("pricing") or {}).get("currency") or "CNY")
    except Exception:  # noqa: BLE001
        return "CNY"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def endpoint_url() -> str:
    """实际调用的端点 URL。

    走 `llm.profile_config()` 而不是直接读 `load_config()["url"]`：url 在配置里是
    `default.url` / `profiles.<name>.url`，还可能由 `LLM_URL` 环境变量兜底，
    `profile_config()` 是仓库里唯一把这三种来源合并好的口径。
    """
    url = ""
    try:
        from ..integrations import llm as llm_layer
        url = str((llm_layer.profile_config("chat") or {}).get("url") or "")
    except Exception:  # noqa: BLE001 - 记账不该弄崩主流程
        url = ""
    return url or os.environ.get("LLM_URL") or os.environ.get("AUDIT_LLM_URL") or ""


def endpoint_host() -> str:
    """实际调用的模型端点 host（同名模型两家都能用，单价可能差几倍，图里要标出来）。"""
    try:
        return urllib.parse.urlparse(endpoint_url()).hostname or ""
    except Exception:  # noqa: BLE001
        return ""


def provider_of(host: str) -> str:
    """把端点 host 映射成价格表前缀（`siliconflow` / `deepseek`）；认不出返回空串。"""
    text = str(host or "").strip().lower()
    for needle, name in _PROVIDER_HOSTS:
        if needle in text:
            return name
    return ""


def provider_of_model(model: str) -> str:
    """按配置把模型名映射回它实际跑的端点，看是哪一家。

    混用端点时全局 `endpoint` 只代表 `chat` 档，辩论档可能跑在另一家；同一模型名
    两家单价差约 2.7 倍，所以成交价要逐行按模型判。同一模型被多个档指向不同家时
    返回空串——不确定就不猜，退回全局口径。
    """
    name = str(model or "").strip()
    if not name:
        return ""
    try:
        from ..integrations import llm as llm_layer
        cfg = llm_layer.load_config()
    except Exception:  # noqa: BLE001 - 记账不该弄崩主流程
        return ""
    found = set()
    for profile in (cfg.get("profiles") or {}):
        try:
            prof = llm_layer.profile_config(profile) or {}
        except Exception:  # noqa: BLE001
            continue
        if str(prof.get("model") or "") != name:
            continue
        try:
            host = urllib.parse.urlparse(str(prof.get("url") or "")).hostname or ""
        except Exception:  # noqa: BLE001
            host = ""
        one = provider_of(host)
        if one:
            found.add(one)
    return found.pop() if len(found) == 1 else ""


def cost_of(model: str, prompt: int, cached: int, completion: int,
            table: Optional[Dict[str, Any]] = None,
            provider: Optional[str] = None) -> tuple[float, bool]:
    """返回 `(金额, 是否已定价)`。未定价按 0 计并标记，不编一个价格出来。

    ``provider`` 给了就先查 ``provider:model`` 这类键（同一模型名硅基/官方单价不同），
    查不到再退回裸 ``model``；两者都没有按 0 计并进 `missing`。
    """
    table = price_table() if table is None else table
    price = table.get(f"{provider}:{model}") if provider else None
    if not isinstance(price, dict):
        price = table.get(model)
    if not isinstance(price, dict):
        return 0.0, False
    cached = min(max(cached, 0), max(prompt, 0))
    amount = ((prompt - cached) * float(price.get("input") or 0)
              + cached * float(price.get("cached_input") or 0)
              + completion * float(price.get("output") or 0)) / UNIT_TOKENS
    return amount, True


@dataclass
class UsageLedger:
    """按「模型」累计：同一模型被几个环节用过，合并成一行。"""

    rows: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    calls: int = 0

    def add(self, caller: str, usage: Any, model: str = "") -> None:
        if not isinstance(usage, dict):
            return
        name = str(usage.get("model") or model or "").strip() or "未知模型"
        prompt = _int(usage.get("prompt_tokens") or usage.get("prompt"))
        cached = _int(usage.get("cached_tokens") or usage.get("cached"))
        completion = _int(usage.get("completion_tokens") or usage.get("completion"))
        if not (prompt or cached or completion):
            return
        row = self.rows.setdefault(name, {
            "model": name, "prompt": 0, "cached": 0, "completion": 0,
            "calls": 0, "callers": [],
        })
        row["prompt"] += prompt
        row["cached"] += min(cached, prompt) if prompt else cached
        row["completion"] += completion
        row["calls"] += 1
        tag = str(caller or "").strip()
        if tag and tag not in row["callers"]:
            row["callers"].append(tag)
        self.calls += 1

    def merge(self, other: "UsageLedger") -> None:
        for row in other.rows.values():
            self.rows.setdefault(row["model"], {
                "model": row["model"], "prompt": 0, "cached": 0,
                "completion": 0, "calls": 0, "callers": [],
            })
            mine = self.rows[row["model"]]
            for key in ("prompt", "cached", "completion", "calls"):
                mine[key] += int(row.get(key) or 0)
            for tag in row.get("callers") or []:
                if tag not in mine["callers"]:
                    mine["callers"].append(tag)
        self.calls += other.calls

    def summary(self, table: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """给图/报告用的汇总：逐模型 token + 金额 + 合计。

        混用两家端点时逐行按模型选价（`provider_of_model`），不拿 `chat` 档的端点
        一刀切——否则跑在官方的那一档会按硅基单价记，反过来也一样。

        `providers` 只列**实际用到的**那几家（由 row 推出），不复读 `chat` 档端点：
        否则只跑了一家的账也会被标成「混用端点」。
        """
        table = price_table() if table is None else table
        endpoint = endpoint_host()
        provider = provider_of(endpoint)
        rows: List[Dict[str, Any]] = []
        missing: List[str] = []
        total = 0.0
        seen_providers: set = set()
        for row in sorted(self.rows.values(),
                          key=lambda r: (-(r["prompt"] + r["completion"]), r["model"])):
            row_provider = provider_of_model(row["model"]) or provider
            if row_provider:
                seen_providers.add(row_provider)
            amount, priced = cost_of(row["model"], row["prompt"], row["cached"],
                                     row["completion"], table, provider=row_provider or None)
            if not priced:
                missing.append(row["model"])
            total += amount
            rows.append({**row, "cost": amount, "priced": priced,
                         "provider": row_provider,
                         "total": row["prompt"] + row["completion"]})
        return {
            "rows": rows,
            "total": total,
            "currency": currency(),
            "missing": missing,
            "calls": self.calls,
            "unit_tokens": UNIT_TOKENS,
            "endpoint": endpoint,
            "provider": provider,
            "providers": sorted(seen_providers),
        }


def from_usage(usage: Any, model: str = "", caller: str = "") -> "UsageLedger":
    """只有一个总 usage（老路径/别处来的）时，用它可以拼一份单行账。"""
    ledger = UsageLedger()
    ledger.add(caller, usage, model=model)
    return ledger
