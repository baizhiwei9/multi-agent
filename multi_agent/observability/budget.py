"""启动预算：先看今天用了多少、还剩多少，再决定要不要省钱。

为什么单独一层
--------------
`integrations/llm.py` 的 profile 分档（fast / deep / debate / judge）是按**任务难度**
选模型；但「今天还剩多少预算、要不要切到便宜档」以前没有人回答。这里补上：

    current()         进程内缓存的预算快照（给 llm/chat 钩子用，**不联网**）
    probe()           汇总本机用量账本 + 配置上限 → normal / economy / critical
    route(profile)    按模式给出这一档实际走哪档 / 要不要跳过
    probe_balance()   联网查供应商账户余额（可选，显式调用才查）
    status()          CLI `budget-status` 的入口

四档模式
--------
| 模式 | 触发 | 行为 |
|---|---|---|
| `normal`   | 剩余比例 > economy_ratio | 不改档 |
| `economy`  | 剩余比例 ≤ economy_ratio | 贵的档按 `economy_map` 降到便宜档 |
| `critical` | 剩余比例 ≤ critical_ratio（或已用超上限） | 按 `critical_map` 降档，`critical_skip` 里的档位直接不调（返回 degraded，调用方走规则降级） |
| `disabled` | `MULTI_AGENT_BUDGET_DISABLE=1` | 不改档 |

没有配置任何上限时模式是 `normal`（`limits_configured=False`），只报告已用量，
**不会擅自拦调用**。要启用自动省钱：在 `config/llm.json` 的 `budget` 里填
`day_token_limit` 或 `day_cost_limit`（0 = 不设上限）。

口径（写清楚，避免夸大）
------------------------
- 「今天用了多少」来自 `observability/usage_store.py` 的每日 JSONL 账本（端点回包里的
  真实 usage；没回 usage 的调用不计 token / 不计费用）。
- 上限来自 `config/llm.json` 的 `budget.day_token_limit` / `budget.day_cost_limit`，
  或环境变量 `MULTI_AGENT_BUDGET_TOKEN_LIMIT` / `MULTI_AGENT_BUDGET_COST_LIMIT`。
- 供应商余额（SiliconFlow `/v1/user/info`、DeepSeek `/user/balance`）只在显式调用
  `probe_balance()`（CLI `budget-status --balance`）时联网查；失败返回 None 不编数。
  换算成「大约还能用多少 token」按 `reference_model` 的输入单价估，只是量级参考。
- 费用是按 `config/llm.json` 的单价**估算**，不是供应商账单；未定价模型按 0 计并在
  `missing` 里标出。
- 强制开关：`MULTI_AGENT_BUDGET_MODE=normal|economy|critical`（调试/测试用）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: 内置兜底默认值；与仓库根 config/llm.json 的 budget 块保持一致
DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "day_token_limit": 0,
    "day_cost_limit": 0,
    "economy_ratio": 0.3,
    "critical_ratio": 0.1,
    "economy_map": {"debate": "detective_deep", "planner": "detective_deep"},
    "critical_map": {"debate": "detective_fast", "planner": "detective_fast",
                     "detective_deep": "detective_fast"},
    "critical_skip": ["logger", "judge", "test_plan"],
    "reference_model": "deepseek-ai/DeepSeek-V4.1-Flash",
    "state_ttl_s": 60,
    "balance_timeout_s": 3.0,
}

_MODES = ("normal", "economy", "critical")

_CACHE: Dict[str, Any] = {"ts": 0.0, "state": None}
_LOCK = threading.RLock()


def reset_cache() -> None:
    """清掉进程内缓存（测试或切换配置后用）。"""
    with _LOCK:
        _CACHE["ts"] = 0.0
        _CACHE["state"] = None


def _env_limit(name: str) -> Optional[float]:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _clamp01(value: Any, default: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, num))


def policy() -> Dict[str, Any]:
    """读 `config/llm.json` 的 `budget` 块 + 环境变量覆盖；读不到用 DEFAULTS。"""
    out: Dict[str, Any] = json.loads(json.dumps(DEFAULTS))  # 深拷贝防污染
    try:
        from ..integrations import llm as llm_layer
        cfg = llm_layer.load_config() or {}
    except Exception:  # noqa: BLE001 - 预算配置读不到不能拦调用
        cfg = {}
    block = cfg.get("budget")
    if isinstance(block, dict):
        for key, value in block.items():
            if str(key).startswith("_"):
                continue
            out[key] = value
    tok = _env_limit("MULTI_AGENT_BUDGET_TOKEN_LIMIT")
    if tok is not None:
        out["day_token_limit"] = tok
    cost = _env_limit("MULTI_AGENT_BUDGET_COST_LIMIT")
    if cost is not None:
        out["day_cost_limit"] = cost
    if str(os.environ.get("MULTI_AGENT_BUDGET_DISABLE") or "").strip().lower() \
            in ("1", "true", "yes", "on"):
        out["enabled"] = False
    out["economy_ratio"] = _clamp01(out.get("economy_ratio"), DEFAULTS["economy_ratio"])
    out["critical_ratio"] = _clamp01(out.get("critical_ratio"), DEFAULTS["critical_ratio"])
    if out["critical_ratio"] > out["economy_ratio"]:
        out["critical_ratio"], out["economy_ratio"] = (
            out["economy_ratio"], out["critical_ratio"])
    for key in ("economy_map", "critical_map"):
        if not isinstance(out.get(key), dict):
            out[key] = dict(DEFAULTS[key])
    if not isinstance(out.get("critical_skip"), list):
        out["critical_skip"] = list(DEFAULTS["critical_skip"])
    return out


# ─────────────────────────────────────────────────────── 用量与探测
def _usage_today(now: Optional[datetime] = None,
                 root: Optional[Path] = None) -> Dict[str, Any]:
    """今天的账本汇总（token 数、估算费用、是否已用超上限交给 probe 判）。"""
    from . import usage_store

    day = (now or datetime.now().astimezone()).astimezone().date()
    summary = usage_store.daily_summary(day, root=root)
    tokens = sum(int(row.get("total") or 0) for row in (summary.get("rows") or []))
    return {
        "date": day.isoformat(),
        "tokens": tokens,
        "cost": float(summary.get("total") or 0.0),
        "currency": str(summary.get("currency") or "CNY"),
        "calls": int(summary.get("calls") or 0),
        "events": int(summary.get("events") or 0),
        "missing": list(summary.get("missing") or []),
    }


def _plan_for_mode(mode: str, pol: Dict[str, Any]) -> Dict[str, Any]:
    """该模式下路由会做什么，给 status / 文档看。"""
    if mode == "economy":
        return {"downgrade": dict(pol.get("economy_map") or {})}
    if mode == "critical":
        merged = {**(pol.get("economy_map") or {}), **(pol.get("critical_map") or {})}
        return {"downgrade": merged, "skip": list(pol.get("critical_skip") or [])}
    return {}


def probe(now: Optional[datetime] = None, root: Optional[Path] = None,
          force_mode: Optional[str] = None) -> Dict[str, Any]:
    """汇总一次：用了多少、还剩多少、进入哪一档。

    不联网。供应商余额见 `probe_balance()`。
    """
    pol = policy()
    used = _usage_today(now, root)
    tok_limit = float(pol.get("day_token_limit") or 0)
    cost_limit = float(pol.get("day_cost_limit") or 0)
    rem_tokens = (tok_limit - used["tokens"]) if tok_limit > 0 else None
    rem_cost = (cost_limit - used["cost"]) if cost_limit > 0 else None

    ratios: List[float] = []
    if tok_limit > 0:
        ratios.append(max(0.0, float(rem_tokens or 0)) / tok_limit)
    if cost_limit > 0:
        ratios.append(max(0.0, float(rem_cost or 0)) / cost_limit)
    limits_configured = bool(ratios)
    exhausted = bool(ratios) and min(ratios) <= 0.0

    forced = str(force_mode or os.environ.get("MULTI_AGENT_BUDGET_MODE") or "").strip().lower()
    mode = "normal"
    reason = ""
    if not pol.get("enabled", True):
        mode = "disabled"
        reason = "MULTI_AGENT_BUDGET_DISABLE=1，不改档"
    elif forced in _MODES:
        mode = forced
        reason = f"MULTI_AGENT_BUDGET_MODE={forced} 强制"
    elif ratios:
        ratio = min(ratios)
        if ratio <= pol["critical_ratio"]:
            mode = "critical"
            reason = f"剩余比例 {ratio:.0%} ≤ critical_ratio {pol['critical_ratio']:.0%}"
        elif ratio <= pol["economy_ratio"]:
            mode = "economy"
            reason = f"剩余比例 {ratio:.0%} ≤ economy_ratio {pol['economy_ratio']:.0%}"
        else:
            mode = "normal"
            reason = f"剩余比例 {ratio:.0%} > economy_ratio {pol['economy_ratio']:.0%}"
    else:
        mode = "normal"
        reason = "未设置日预算上限（day_token_limit / day_cost_limit 均为 0），不改档"

    snap: Dict[str, Any] = {
        "mode": mode,
        "reason": reason,
        "enabled": bool(pol.get("enabled", True)),
        "limits_configured": limits_configured,
        "exhausted": exhausted,
        "limits": {
            "day_token_limit": tok_limit,
            "day_cost_limit": cost_limit,
            "currency": used["currency"],
            "economy_ratio": pol["economy_ratio"],
            "critical_ratio": pol["critical_ratio"],
        },
        "used": used,
        "remaining": {"tokens": rem_tokens, "cost": rem_cost},
        "plan": _plan_for_mode(mode, pol),
        "checked_at": (now or datetime.now().astimezone()).astimezone().isoformat(
            timespec="seconds"),
    }
    return snap


def current(now: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
    """进程内缓存的预算快照（TTL 取配置 `budget.state_ttl_s`，默认 60 秒）。

    llm/chat 每次调用前都会读它；不联网，只读本机账本，开销可忽略。
    """
    pol = policy()
    try:
        ttl = float(pol.get("state_ttl_s") or 60)
    except (TypeError, ValueError):
        ttl = 60.0
    with _LOCK:
        cached = _CACHE.get("state")
        if not force and isinstance(cached, dict) and (time.time() - _CACHE["ts"]) < ttl:
            return cached
        state = probe(now=now, force_mode=None)
        _CACHE["state"] = state
        _CACHE["ts"] = time.time()
        return state


# ─────────────────────────────────────────────────────── 路由（钩子）
def route(profile: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """调用前钩子：按当前预算模式决定这一档的实际去向。

    返回 `{"profile": 实际档位, "requested": 请求档位, "mode": 模式,
            "action": none|downgrade|skip, "reason": 说明}`。

    `params["budget_exempt"] = True` 时不改档（最高优先级的调用显式豁免）。
    """
    name = str(profile or "chat").strip() or "chat"
    params = params if isinstance(params, dict) else {}
    out: Dict[str, Any] = {"profile": name, "requested": name, "mode": "normal",
                           "action": "none", "reason": ""}
    if params.get("budget_exempt"):
        return out
    state = current()
    mode = str(state.get("mode") or "normal")
    out["mode"] = mode
    if mode not in ("economy", "critical"):
        return out
    pol = policy()
    downgrades: Dict[str, Any] = {}
    if mode == "economy":
        downgrades = dict(pol.get("economy_map") or {})
    elif mode == "critical":
        downgrades = {**(pol.get("economy_map") or {}),
                      **(pol.get("critical_map") or {})}
        skip = set(map(str, pol.get("critical_skip") or []))
        if name in skip:
            out.update({
                "action": "skip",
                "reason": (f"预算模式 critical（{state.get('reason') or '剩余不足'}），"
                           f"非必需档位 {name} 暂停调用"),
            })
            return out
    target = downgrades.get(name)
    if target and str(target) != name:
        out.update({
            "profile": str(target),
            "action": "downgrade",
            "reason": f"预算模式 {mode}：{name} 降为 {target}",
        })
    return out


# ─────────────────────────────────────────────────────── 供应商余额（联网，可选）
def _base_url(url: str) -> str:
    u = str(url or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")]
    if u.endswith("/v1"):
        u = u[:-3]
    return u


def _provider_of_host(host: str) -> str:
    text = str(host or "").lower()
    if "siliconflow" in text:
        return "siliconflow"
    if "deepseek" in text:
        return "deepseek"
    return ""


def _balance_endpoint(provider: str, base: str) -> str:
    if provider == "siliconflow":
        return base + "/v1/user/info"
    if provider == "deepseek":
        return base + "/user/balance"
    return ""


def _parse_balance(provider: str, data: Any) -> Tuple[Optional[float], str]:
    """把供应商余额回包解析成 `(余额, 币种)`；认不出返回 `(None, "")`，不编数。"""
    if provider == "siliconflow":
        block = data.get("data") if isinstance(data, dict) else None
        if isinstance(block, dict):
            for key in ("totalBalance", "balance", "chargeBalance"):
                value = block.get(key)
                if value in (None, ""):
                    continue
                try:
                    return float(value), "CNY"
                except (TypeError, ValueError):
                    continue
        return None, ""
    if provider == "deepseek":
        infos = data.get("balance_infos") if isinstance(data, dict) else None
        if isinstance(infos, list):
            for info in infos:
                if not isinstance(info, dict):
                    continue
                value = info.get("total_balance")
                if value in (None, ""):
                    continue
                try:
                    return float(value), str(info.get("currency") or "CNY")
                except (TypeError, ValueError):
                    continue
        return None, ""
    return None, ""


def _reference_input_price(model: str) -> float:
    """参考模型每百万 token 的输入单价（元）；查不到返回 0。"""
    try:
        from .cost import price_table
        table = price_table()
        row = table.get(model) if isinstance(table, dict) else None
        if isinstance(row, dict):
            return float(row.get("input") or 0)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def probe_balance(timeout_s: Optional[float] = None,
                  now: Optional[datetime] = None) -> Dict[str, Any]:
    """联网查配置里各供应商端点的账户余额（显式调用才查，失败不抛）。

    目前识别 SiliconFlow（`/v1/user/info`）与 DeepSeek（`/user/balance`）。
    余额按 `budget.reference_model` 的输入单价粗换成「还能用多少 token」。
    """
    pol = policy()
    try:
        timeout = float(timeout_s or pol.get("balance_timeout_s") or 3.0)
    except (TypeError, ValueError):
        timeout = 3.0
    rows: List[Dict[str, Any]] = []
    try:
        from ..integrations import llm as llm_layer
        cfg = llm_layer.load_config() or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    names = sorted(set(list((cfg.get("profiles") or {}).keys()) + ["chat"]))
    seen = set()
    targets: List[Tuple[str, str, str]] = []
    for name in names:
        try:
            prof = llm_layer.profile_config(name)
        except Exception:  # noqa: BLE001
            continue
        url = str(prof.get("url") or "").strip()
        token = str(prof.get("token") or "").strip()
        if not url or not token:
            continue
        host = urllib.parse.urlparse(url).hostname or ""
        provider = _provider_of_host(host)
        if not provider:
            continue
        base = _base_url(url)
        endpoint = _balance_endpoint(provider, base)
        if not endpoint:
            continue
        key = (endpoint, token)
        if key in seen:
            continue
        seen.add(key)
        targets.append((provider, endpoint, token))

    ref_model = str(pol.get("reference_model") or "")
    ref_price = _reference_input_price(ref_model)
    for provider, endpoint, token in targets:
        row: Dict[str, Any] = {"provider": provider, "url": endpoint,
                               "ok": False, "balance": None, "currency": ""}
        try:
            req = urllib.request.Request(endpoint, method="GET", headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            balance, currency = _parse_balance(provider, data)
            row["ok"] = balance is not None
            row["balance"] = balance
            row["currency"] = currency
            if balance is not None and ref_price > 0 and currency == "CNY":
                row["tokens_est"] = int(balance / ref_price * 1_000_000)
                row["reference_model"] = ref_model
        except Exception as e:  # noqa: BLE001 - 查余额失败不影响主流程
            row["error"] = f"{type(e).__name__}: {e}"
        rows.append(row)

    token_est = None
    if rows:
        vals = [r.get("tokens_est") for r in rows if r.get("ok")
                and isinstance(r.get("tokens_est"), int)]
        token_est = sum(vals) if vals else None
    return {
        "ok": any(r.get("ok") for r in rows),
        "rows": rows,
        "tokens_est": token_est,
        "reference_model": ref_model,
        "checked_at": (now or datetime.now().astimezone()).astimezone().isoformat(
            timespec="seconds"),
    }


def status(refresh: bool = False, balance: bool = False,
           now: Optional[datetime] = None) -> Dict[str, Any]:
    """CLI `budget-status` 入口：当前模式 + 可选联网余额。"""
    state = current(now=now, force=refresh or balance)
    out = dict(state)
    if balance:
        info = probe_balance(now=now)
        out["balance"] = info
        if info.get("tokens_est") is not None:
            out["balance_tokens_est"] = info["tokens_est"]
    return out


def _money(value: Any, code: str = "CNY") -> str:
    prefix = "¥" if code == "CNY" else f"{code} "
    return f"{prefix}{float(value or 0):.4f}"


def describe(state: Dict[str, Any]) -> str:
    """把 status() 的结果渲染成人能看懂的几行。"""
    mode = str(state.get("mode") or "normal")
    used = state.get("used") or {}
    lim = state.get("limits") or {}
    rem = state.get("remaining") or {}
    code = str(used.get("currency") or "CNY")
    lines = [
        f"预算模式：{mode}（{state.get('reason') or ''}）",
        f"今日已用：{int(used.get('tokens') or 0)} tokens / "
        f"{_money(used.get('cost'), code)}（{used.get('calls', 0)} 次计量调用，"
        f"日期 {used.get('date') or '-'}）",
    ]
    tok_limit = float(lim.get("day_token_limit") or 0)
    cost_limit = float(lim.get("day_cost_limit") or 0)
    if tok_limit > 0 and rem.get("tokens") is not None:
        lines.append(f"今日 token 上限 {int(tok_limit)}，剩余 {int(max(0, rem['tokens']))}")
    if cost_limit > 0 and rem.get("cost") is not None:
        lines.append(f"今日费用上限 {_money(cost_limit, code)}，"
                     f"剩余 {_money(max(0, rem['cost']), code)}")
    if not state.get("limits_configured"):
        lines.append("未设置日预算上限：不改档（在 config/llm.json 的 budget 里填 "
                     "day_token_limit / day_cost_limit 启用自动省钱）")
    plan = state.get("plan") or {}
    if plan.get("downgrade"):
        pairs = "，".join(f"{k}→{v}" for k, v in plan["downgrade"].items())
        lines.append("降档映射：" + pairs)
    if plan.get("skip"):
        lines.append("暂停调用档位：" + "、".join(map(str, plan["skip"])))
    bal = state.get("balance")
    if isinstance(bal, dict):
        for row in bal.get("rows") or []:
            if row.get("ok"):
                est = row.get("tokens_est")
                extra = f"，约 {est} tokens（按 {bal.get('reference_model')} 输入价）" \
                    if est is not None else ""
                lines.append(f"账户余额：{row.get('provider')} "
                             f"{row.get('balance')} {row.get('currency')}{extra}")
            else:
                lines.append(f"账户余额：{row.get('provider')} 查询失败"
                             f"（{row.get('error') or '无数据'}）")
        if not (bal.get("rows") or []):
            lines.append("账户余额：没有可查的供应商端点（配置里没有 siliconflow / deepseek）")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m multi_agent.observability.budget")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--refresh", action="store_true", help="忽略缓存重新汇总")
    ap.add_argument("--balance", action="store_true", help="联网查供应商账户余额")
    args = ap.parse_args(argv)
    state = status(refresh=args.refresh, balance=args.balance)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2, default=str))
    else:
        print(describe(state))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())