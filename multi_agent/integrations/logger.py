"""日志官（logger）：把一次运行里的「遗憾」记成可追溯、可累积的台账。

为什么单独一个角色
-----------------
Supervisor 只管送审、Reporter 只管写报告、审计官只管挑错，没人负责回答
「这次哪里没做好、下次补什么」。日志官在 Supervisor 之后、Reporter 之前接一次，
把遗憾按用户口径分成三类：

    gap  数据 / 能力缺口（DataHub 取不到、上游失败 / 跳过 / 降级）
    dev  可继续开发（这次没做、下次能做）
    opt  可继续优化（能跑但不够好：截断、回退、引用超限）

台账跨 run 累积在 `logger_backlog.json`：下次运行先看「仍未解决」，
补齐后显式 `resolve` 关单。**不自动关单**，避免把没修好的当修好。

三条硬规矩（与 Reporter / Supervisor 一致）
------------------------------------------
1. **零 token**：只读上游结果与运行状态，纯规则归类；
2. **有据可查**：每条都带来源（显式提交 / 步骤名 / 字段路径）与首次出现时间；
3. **不重算**：日志不补数、不估数，只记录「缺什么、为什么缺、下次怎么办」。

调用方式
--------
流水线里（推荐，由 Coordinator 注入运行状态）：

    {"name": "log", "capability": "logger", "action": "record",
     "params": {"out_dir": "${params.out_dir}", "project": "game-server",
                "regrets": "${params.regrets}"},
     "depends_on": ["ledger"], "run_on_skipped": True, "with_run_state": True}

直接调用：

    from multi_agent.integrations.logger import record
    record({"out_dir": "out", "regrets": ["DataHub 没有游戏经济指标序列"]})

外部框架（Balis AI / 游戏框架 / 技能）跑完把遗憾交给它（CMD 派活，不是模型互 @）：

    client.submit("logger", "record", {"out_dir": ..., "run_id": ...,
                  "regrets": [{"category": "gap", "subject": "…",
                               "detail": "…", "next_action": "…"}]})

角色间只走 Hub 的 `capability + action` 命令（HTTP / TCP 传输层），日志官是一个
Worker 进程，不参与大模型对话。默认 **0 token**；只有显式 `llm: true` 时才向
`llm/chat` 发一条命令做归纳，profile 固定 `logger`（`config/llm.json` 里配的是
中档模型，不是辩论用的 V4-Pro），失败只标注、不阻断台账与日志。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: 三类遗憾（顺序即报告里的小节顺序）
CATEGORIES = ("gap", "dev", "opt")
#: 类别 -> 中文名
CATEGORY_LABELS = {"gap": "数据 / 能力缺口", "dev": "可继续开发", "opt": "可继续优化"}
#: 类别别名（显式提交时常写成中文或英文变体）
_CATEGORY_ALIASES = {
    "gap": "gap", "data": "gap", "data_gap": "gap", "missing": "gap",
    "defect": "gap", "failure": "gap", "缺": "gap", "缺口": "gap",
    "数据": "gap", "数据缺口": "gap", "遗憾": "gap",
    "dev": "dev", "develop": "dev", "todo": "dev", "开发": "dev",
    "继续开发": "dev", "可继续开发": "dev",
    "opt": "opt", "optimize": "opt", "improve": "opt", "优化": "opt",
    "可继续优化": "opt", "改进": "opt",
}
#: 优先级（缺省按类别给）
_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_DEFAULT_PRIORITY = {"gap": "medium", "dev": "medium", "opt": "low"}

#: 扫描上游结果时最多下钻的层数 / 节点数（防止把大对象整棵摊开）
_MAX_DEPTH = 6
_MAX_NODES = 400
#: 聚合/元数据键：里面的 `error` 是计数、`ok` 是统计位，不是"这次出了错"，不扫
_SKIP_DEEP = {"counts", "stats", "metrics", "totals", "meta", "timing", "timings",
              "elapsed", "durations", "cost", "usage", "artifacts", "files", "items",
              "notes", "findings", "warnings", "chunks", "diff"}
#: 送回 Hub 的条目上限（正文落盘，不靠回包传全量）
_RETURN_ITEMS = 20


# ═══════════════════════════════════════════════════════ 小工具
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _as_text(value: Any, limit: int = 400) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _fingerprint(category: str, subject: str) -> str:
    raw = f"{category}|{subject.strip().lower()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _category(value: Any, subject: str = "") -> str:
    text = str(value or "").strip().lower()
    if text in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[text]
    # 没给类别时按关键词猜，猜不出算"可继续开发"
    joined = f"{value or ''} {subject}"
    if any(k in joined for k in ("取不到", "缺失", "缺口", "没有数据", "失败", "超时",
                                 "跳过", "降级", "DataHub")):
        return "gap"
    if any(k in joined for k in ("优化", "提速", "精简", "调参", "减少", "截断")):
        return "opt"
    return "dev"


def _priority(value: Any, category: str, step_state: str = "") -> str:
    text = str(value or "").strip().lower()
    if text in _PRIORITY_ORDER:
        return text
    if step_state == "failed":
        return "high"
    return _DEFAULT_PRIORITY.get(category, "medium")


# ═══════════════════════════════════════════════════════ 采集：显式提交
def _from_explicit(regrets: Any) -> List[Dict[str, Any]]:
    """把调用方交来的遗憾规整成条目（str 也收）。"""
    out: List[Dict[str, Any]] = []
    if regrets is None:
        return out
    items = regrets if isinstance(regrets, list) else [regrets]
    for item in items:
        if isinstance(item, str):
            subject = _as_text(item, 200)
            if not subject:
                continue
            out.append({"category": _category("", subject), "subject": subject,
                        "detail": "", "source": "explicit"})
            continue
        if not isinstance(item, dict):
            continue
        subject = _as_text(item.get("subject") or item.get("title") or item.get("name"), 200)
        detail = _as_text(item.get("detail") or item.get("description") or item.get("why"), 600)
        if not subject and detail:
            subject = detail[:120]
        if not subject:
            continue
        cat = _category(item.get("category") or item.get("type"), subject)
        out.append({
            "category": cat,
            "subject": subject,
            "detail": detail,
            "source": _as_text(item.get("source"), 80) or "explicit",
            "step": _as_text(item.get("step"), 80) or None,
            "next_action": _as_text(item.get("next_action") or item.get("todo"), 300),
            "priority": _priority(item.get("priority"), cat),
            "evidence": item.get("evidence") if isinstance(item.get("evidence"), dict) else None,
        })
    return out


# ═══════════════════════════════════════════════════════ 采集：上游结果
def _walk(value: Any, path: str, depth: int, budget: List[int],
          out: List[Dict[str, Any]]) -> None:
    """递归扫上游结果里的"缺 / 降级 / 失败 / 回退 / 截断"信号。

    只认结构化的键，不猜自然语言；同一节点命中多条时只记第一条，
    避免一个 `data_ok=false` 连带把 `gap`、`missing` 记成三条重复账。
    """
    if depth > _MAX_DEPTH or budget[0] <= 0 or not isinstance(value, (dict, list)):
        return
    budget[0] -= 1
    if isinstance(value, list):
        for i, item in enumerate(value[:40]):
            _walk(item, f"{path}[{i}]", depth + 1, budget, out)
        return

    def add(cat: str, subject: str, detail: Any = "", **extra: Any) -> None:
        out.append({"category": cat, "subject": subject,
                    "detail": _as_text(detail, 400), "source": f"field:{path}",
                    "step": _root_step(path), "next_action": "", **extra})

    hit = False
    if value.get("data_ok") is False:
        add("gap", f"{path} 数据不完整", value.get("gap") or value.get("reason")
            or "上游标记 data_ok=false")
        hit = True
    if value.get("degraded") is True and not hit:
        add("gap", f"{path} 降级返回", value.get("reason") or "上游标记 degraded=true")
        hit = True
    if value.get("no_source") is True and not hit:
        add("gap", f"{path} 没有可用数据源", value.get("reason") or "上游标记 no_source=true")
        hit = True
    if value.get("ok") is False and not hit:
        add("gap", f"{path} 未通过", value.get("reason") or value.get("error")
            or "上游返回 ok=false")
        hit = True
    if value.get("missing") and not hit:
        add("gap", f"{path} 存在缺失项", value.get("missing"))
        hit = True
    err = value.get("error")
    if err and not hit and (isinstance(err, str) or
                            (isinstance(err, dict) and (err.get("code") or err.get("message")))):
        add("gap", f"{path} 报错", err)
        hit = True

    # 非缺口类：能跑但不够好
    if value.get("truncated") is True:
        add("opt", f"{path} 内容被截断",
            f"{value.get('chars')} 字 > 上限 {value.get('chars_limit')}",
            next_action="拆分送审件或提高 audit.max_output_chars")
    if value.get("over_cited") is True:
        add("opt", f"{path} 引用超限",
            f"多出 {value.get('extra_citations')} 处",
            next_action="删减引用后重送，或调整 audit.max_citations")
    if value.get("open") is True or value.get("fallback") is True:
        add("opt", f"{path} 使用了回退路径",
            value.get("note") or value.get("reason") or "上游标记 fallback=true",
            next_action="补齐主路径数据源，去掉回退")

    # 审计 findings 只汇成一条：报告里已有逐条结论，日志要的是"还剩什么没修"，
    # 逐条复制会把台账灌成审计结论的副本，反而看不出真正的遗憾。
    findings = [f for f in (value.get("findings") or []) if isinstance(f, dict)]
    if findings:
        errors = [f for f in findings
                  if str(f.get("severity") or "").lower() in ("error", "critical", "fail")]
        warns = [f for f in findings
                 if str(f.get("severity") or "").lower() in ("warn", "warning")]
        codes = "、".join(_as_text(f.get("code"), 40) for f in (errors or warns)[:5])
        if errors:
            add("gap", f"{path} 审计未通过（{len(errors)} error / {len(warns)} warn）",
                codes or "详见报告审计结论", priority="high",
                next_action="按报告里的审计 findings 修复后重跑")
        elif warns:
            add("opt", f"{path} 审计有提示（{len(warns)} warn）", codes,
                next_action="评估这些提示是否影响交付口径")

    for warning in value.get("warnings") or []:
        if isinstance(warning, dict):
            add("gap", f"{path} 告警：{warning.get('step') or ''}",
                warning.get("reason") or warning.get("message"))

    # 下钻（只走容器，跳过已知的大块）
    for key, child in value.items():
        if key in _SKIP_DEEP:
            continue
        if isinstance(child, (dict, list)):
            _walk(child, f"{path}.{key}", depth + 1, budget, out)


def _root_step(path: str) -> Optional[str]:
    """`parts.build.result.risk` → `build`。"""
    parts = path.split(".")
    if len(parts) >= 2 and parts[0] == "parts":
        return parts[1]
    return None


def _from_parts(parts: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(parts, dict):
        return out
    for name, value in parts.items():
        _walk(value, f"parts.{name}", 0, [_MAX_NODES], out)
    return out


# ═══════════════════════════════════════════════════════ 采集：运行状态
def _from_run(run: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """从 Coordinator 注入的 `_run` 里摘失败/跳过/降级步骤与 warnings。"""
    out: List[Dict[str, Any]] = []
    if not isinstance(run, dict):
        return out, []
    steps = run.get("steps") or []
    for step in steps:
        if not isinstance(step, dict):
            continue
        name = _as_text(step.get("name"), 60)
        state = str(step.get("state") or "")
        cap = _as_text(step.get("capability"), 30)
        action = _as_text(step.get("action"), 40)
        err = step.get("error") or {}
        message = _as_text(err.get("message") if isinstance(err, dict) else err, 300)
        code = _as_text(err.get("code") if isinstance(err, dict) else "", 40)

        if state == "failed":
            out.append({"category": "gap", "priority": "high",
                        "subject": f"步骤 {name}（{cap}/{action}）执行失败",
                        "detail": message or "没有错误详情",
                        "source": f"step:{name}", "step": name,
                        "next_action": "看 run 的 error 与上游输入，修复后 resume"})
            continue
        if state == "skipped":
            # when 条件不满足是本轮就该跳过，不算遗憾；上游连坐 / 死锁 / 取值失败才算
            if step.get("when_error"):
                out.append({"category": "gap", "priority": "high",
                            "subject": f"步骤 {name} 的条件路径取不到值",
                            "detail": _as_text(step.get("when_error"), 300),
                            "source": f"step:{name}", "step": name,
                            "next_action": "补上游字段或修正 when.path"})
            elif code in ("upstream_failed", "upstream_skipped", "deadlock"):
                out.append({"category": "gap",
                            "subject": f"步骤 {name} 因依赖被跳过",
                            "detail": message or code,
                            "source": f"step:{name}", "step": name,
                            "next_action": "先修上游失败步骤，再 resume"})
            continue
        if step.get("degraded"):
            out.append({"category": "gap",
                        "subject": f"步骤 {name}（{cap}/{action}）降级完成",
                        "detail": _as_text(step.get("degraded_reason"), 300)
                                  or "结果可用但缺数据",
                        "source": f"step:{name}", "step": name,
                        "next_action": "补数据源或放开权限后重跑该步骤"})

    warnings = []
    for w in run.get("warnings") or []:
        if isinstance(w, dict):
            warnings.append({"category": "gap",
                             "subject": f"运行告警：{w.get('step') or '未知步骤'}",
                             "detail": _as_text(w.get("reason"), 300),
                             "source": "run:warnings", "step": w.get("step")})
    return out, warnings


# ═══════════════════════════════════════════════════════ 台账
def _backlog_path(params: Dict[str, Any]) -> str:
    explicit = params.get("backlog")
    if explicit:
        return os.path.abspath(str(explicit))
    base = params.get("logger_dir") or params.get("out_dir") or "."
    return os.path.join(os.path.abspath(str(base)), "logger_backlog.json")


def _load_backlog(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {"version": 1, "items": [], "next_id": 1}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        # 坏台账不能静默覆盖：留一份副本，再从空台账起
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
        return {"version": 1, "items": [], "next_id": 1, "recovered_from": "corrupt"}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return {"version": 1, "items": [], "next_id": 1}
    data.setdefault("next_id", len(data["items"]) + 1)
    return data


def _save_backlog(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _merge(backlog: Dict[str, Any], found: Iterable[Dict[str, Any]],
           run_id: str, now: str, source: str) -> Dict[str, List[Dict[str, Any]]]:
    """把本轮采到的遗憾并入台账；同指纹只累加次数，不重复建条目。"""
    index = {it.get("fingerprint"): it for it in backlog["items"] if it.get("fingerprint")}
    result = {"new": [], "seen": [], "reopened": []}
    for raw in found:
        cat = raw["category"] if raw["category"] in CATEGORIES else "dev"
        subject = _as_text(raw.get("subject"), 240)
        if not subject:
            continue
        fp = _fingerprint(cat, subject)
        item = index.get(fp)
        if item is None:
            item = {
                "id": f"L-{int(backlog.get('next_id') or 1):04d}",
                "fingerprint": fp,
                "category": cat,
                "subject": subject,
                "detail": _as_text(raw.get("detail"), 600),
                "source": _as_text(raw.get("source"), 120) or source,
                "step": raw.get("step"),
                "next_action": _as_text(raw.get("next_action"), 300),
                "priority": raw.get("priority") or _DEFAULT_PRIORITY.get(cat, "medium"),
                "status": "open",
                "first_seen": now,
                "last_seen": now,
                "seen": 1,
                "runs": [run_id] if run_id else [],
                "closed_at": None,
                "closed_by": None,
                "evidence": raw.get("evidence"),
            }
            backlog["items"].append(item)
            backlog["next_id"] = int(backlog.get("next_id") or 1) + 1
            index[fp] = item
            result["new"].append(item)
            continue

        item["seen"] = int(item.get("seen") or 1) + 1
        item["last_seen"] = now
        if run_id and run_id not in (item.get("runs") or []):
            item.setdefault("runs", []).append(run_id)
        # 描述更完整时更新，但不覆盖已有建议
        if raw.get("detail") and len(str(raw["detail"])) > len(str(item.get("detail") or "")):
            item["detail"] = _as_text(raw["detail"], 600)
        if raw.get("next_action") and not item.get("next_action"):
            item["next_action"] = _as_text(raw["next_action"], 300)
        if _PRIORITY_ORDER.get(str(raw.get("priority"))) is not None:
            old = _PRIORITY_ORDER.get(str(item.get("priority")), 1)
            if _PRIORITY_ORDER[str(raw["priority"])] < old:
                item["priority"] = raw["priority"]
        if item.get("status") == "closed":
            # 已关单又复现：当作回归，重新打开（不悄悄吞掉）
            item["status"] = "open"
            item["closed_at"] = None
            item["closed_by"] = None
            item["reopened"] = True
            result["reopened"].append(item)
        else:
            result["seen"].append(item)
    return result


def _close(backlog: Dict[str, Any], ids: Iterable[str], subjects: Iterable[str],
           by: str, now: str) -> List[Dict[str, Any]]:
    wanted = {str(i).strip() for i in (ids or []) if str(i).strip()}
    wanted_subjects = {_as_text(s, 240).lower() for s in (subjects or []) if str(s).strip()}
    closed: List[Dict[str, Any]] = []
    for item in backlog["items"]:
        if item.get("status") == "closed":
            continue
        if item.get("id") in wanted or str(item.get("subject") or "").lower() in wanted_subjects:
            item["status"] = "closed"
            item["closed_at"] = now
            item["closed_by"] = by
            item.pop("reopened", None)
            closed.append(item)
    return closed


def _sorted_open(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        [i for i in items if i.get("status") == "open"],
        key=lambda i: (_PRIORITY_ORDER.get(str(i.get("priority")), 1),
                       -int(i.get("seen") or 1), str(i.get("first_seen") or "")))


# ═══════════════════════════════════════════════════════ 渲染：日志
def _md_log(ctx: Dict[str, Any], items: List[Dict[str, Any]],
            result: Dict[str, List[Dict[str, Any]]], closed: List[Dict[str, Any]],
            paths: Dict[str, str]) -> str:
    project = ctx.get("project") or ctx.get("pipeline") or "未命名项目"
    run_id = ctx.get("run_id") or "（未提供）"
    open_items = _sorted_open(items)
    counts = {c: sum(1 for i in items if i.get("category") == c) for c in CATEGORIES}
    lines: List[str] = [
        f"# 日志官记录 · {project}",
        "",
        f"- 运行：`{run_id}`",
        f"- 生成时间：{_now()}",
        f"- 台账：`{paths.get('backlog', '')}`（跨运行累积，下次先看这里）",
        f"- 本次：新增 {len(result['new'])} / 复发 {len(result['reopened'])} / "
        f"再次出现 {len(result['seen'])} / 已补齐 {len(closed)} / 仍未解决 {len(open_items)}",
        "",
    ]
    if ctx.get("map_path"):
        lines += [f"- 调用框架图：`{ctx['map_path']}`", ""]
    elif ctx.get("map_note"):
        lines += [f"> {ctx['map_note']}", ""]

    lines += ["## 下次请优先补齐（跨运行未解决）", ""]
    if not open_items:
        lines += ["- 无。上一轮记的遗憾都已补齐。", ""]
    else:
        for item in open_items[:15]:
            lines.append(f"- **{item.get('id')}** [{_priority_cn(item.get('priority'))}] "
                         f"{item.get('subject')}")
            if item.get("detail"):
                lines.append(f"  - 详情：{item['detail']}")
            if item.get("next_action"):
                lines.append(f"  - 建议：{item['next_action']}")
            lines.append(f"  - 出现 {item.get('seen')} 次，首次 {item.get('first_seen')}"
                         + (f"，最近 {item.get('last_seen')}" if item.get("seen", 1) > 1 else ""))
        if len(open_items) > 15:
            lines.append(f"- 其余 {len(open_items) - 15} 项见台账 JSON。")
        lines.append("")

    lines += ["## 本次新增", ""]
    if not result["new"]:
        lines += ["- 本次没有新增遗憾。", ""]
    else:
        for cat in CATEGORIES:
            bucket = [i for i in result["new"] if i.get("category") == cat]
            if not bucket:
                continue
            lines += [f"### {CATEGORY_LABELS[cat]}（{len(bucket)}）", ""]
            for item in bucket:
                lines.append(f"- **{item['id']}** [{_priority_cn(item.get('priority'))}] "
                             f"{item.get('subject')}")
                if item.get("detail"):
                    lines.append(f"  - 详情：{item['detail']}")
                lines.append(f"  - 来源：{item.get('source')}")
                if item.get("next_action"):
                    lines.append(f"  - 建议：{item['next_action']}")
            lines.append("")

    if result["reopened"]:
        lines += ["## 复发（曾关单，本轮又出现）", ""]
        for item in result["reopened"]:
            lines.append(f"- **{item.get('id')}** {item.get('subject')}")
        lines.append("")

    lines += ["## 本次已补齐", ""]
    if not closed:
        lines.append("- 无。")
    else:
        for item in closed:
            lines.append(f"- **{item.get('id')}** {item.get('subject')}"
                         f"（{item.get('closed_by') or '显式关单'}，{item.get('closed_at')}）")
    lines.append("")

    lines += ["## 统计", "",
              f"- 数据 / 能力缺口 {counts['gap']} 条 · 可继续开发 {counts['dev']} 条 · "
              f"可继续优化 {counts['opt']} 条",
              f"- 台账共 {len(items)} 条（未解决 {len(open_items)} 条）", ""]
    if paths.get("report"):
        lines += [f"> 报告与调用框架图与本日志分开产出：报告 `{paths['report']}`、"
                  f"框架图 `{paths.get('map', '')}`。", ""]
    return "\n".join(lines).rstrip() + "\n"


def _priority_cn(value: Any) -> str:
    return {"high": "高", "medium": "中", "low": "低"}.get(str(value), "中")


# ═══════════════════════════════════════════════════════ 动作
def _polish(md: str, params: Dict[str, Any], client: Any) -> Dict[str, Any]:
    """可选：把台账交给 `llm/chat` 的 `logger` 档（中档模型）归纳下一步。

    只做归纳、不改台账；默认不调用（`llm: true` 才走），失败也不影响日志落盘。
    """
    if client is None:
        return {"ok": False, "reason": "未注入 client，跳过了模型归纳"}
    profile = str(params.get("llm_profile") or "logger")
    prompt = (
        "下面是多 Agent 流水线日志官记录的遗憾台账（本次运行）。请只做归纳，"
        "不要编造数据，不要改条目。输出：\n"
        "1) 三条最该下次补齐的（按影响排序）；\n"
        "2) 一句话说明哪类问题重复出现。\n"
        f"\n{md[:4000]}"
    )
    try:
        task = client.submit("llm", "chat",
                             {"prompt": prompt, "profile": profile,
                              "system": "你是日志官，只归纳，不补数据。"},
                             wait=True, timeout_s=float(params.get("llm_timeout_s") or 90))
    except Exception as exc:  # noqa: BLE001 - 模型失败不能阻断日志
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    result = (task or {}).get("result") or {}
    text = str((result or {}).get("text") or "").strip()
    if (task or {}).get("state") != "succeeded" or not text:
        return {"ok": False, "reason": (task or {}).get("error") or "模型没有返回文本"}
    return {"ok": True, "profile": profile, "text": text[:2000]}


def record(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None,
           client: Any = None) -> Dict[str, Any]:
    """采一轮遗憾 → 并入台账 → 落日志 + 调用框架图。"""
    params = params or {}
    ctx = ctx or {}
    run = params.get("_run") if isinstance(params.get("_run"), dict) else {}
    out_dir = os.path.abspath(str(params.get("out_dir") or params.get("logger_dir") or "."))
    os.makedirs(out_dir, exist_ok=True)

    found: List[Dict[str, Any]] = []
    found += _from_explicit(params.get("regrets"))
    found += _from_parts(params.get("parts"))
    run_items, warnings = _from_run(run)
    found += run_items + warnings

    run_id = str(params.get("run_id") or run.get("run_id") or "")
    now = _now()
    backlog_path = _backlog_path(params)
    backlog = _load_backlog(backlog_path)
    merged = _merge(backlog, found, run_id, now, "harvest")

    closed: List[Dict[str, Any]] = []
    explicit_ids = params.get("resolved") or params.get("close") or []
    if isinstance(explicit_ids, str):
        explicit_ids = [explicit_ids]
    if explicit_ids:
        closed += _close(backlog, explicit_ids, [], "显式关单", now)
    recheck = params.get("recheck") or []
    if isinstance(recheck, dict):
        recheck = [recheck]
    for chk in recheck:
        if not isinstance(chk, dict) or not chk.get("ok"):
            continue
        ids = chk.get("id") or chk.get("ids") or []
        if isinstance(ids, str):
            ids = [ids]
        subjects = chk.get("subject") or chk.get("subjects") or []
        if isinstance(subjects, str):
            subjects = [subjects]
        closed += _close(backlog, ids, subjects, chk.get("by") or "复核通过", now)

    _save_backlog(backlog_path, backlog)

    items = backlog["items"]
    open_items = _sorted_open(items)
    paths = {"backlog": backlog_path, "log": os.path.join(out_dir, "logger_log.md"),
             "map": os.path.join(out_dir, "pipeline_map.png"),
             "report": params.get("report_path") or ""}

    # 调用框架图：有运行状态才画（没有 DAG 画不出"谁调用了谁"）
    map_info: Dict[str, Any] = {}
    if run.get("steps") and params.get("map", True) is not False:
        try:
            from ..observability.pipeline_map import render_run

            map_info = render_run(
                run, paths["map"],
                title=params.get("title") or f"调用框架图 · {params.get('pipeline') or run.get('pipeline') or ''}",
                logger_summary={"new": len(merged["new"]), "open": len(open_items),
                                "closed": len(closed), "reopened": len(merged["reopened"])})
        except Exception as exc:  # noqa: BLE001 - 画图失败不能让日志丢
            map_info = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    elif run.get("steps"):
        map_info = {"ok": False, "reason": "调用方关闭了 map"}

    map_note = ""
    if map_info and not map_info.get("ok"):
        map_note = f"调用框架图未生成：{map_info.get('reason') or '画图失败'}"
    render_ctx = {**ctx, "project": params.get("project"), "pipeline": params.get("pipeline"),
                  "run_id": run_id, "map_path": paths["map"] if map_info.get("ok") else "",
                  "map_note": map_note}
    md = _md_log(render_ctx, items, merged, closed, paths)

    # 默认 0 token；显式 llm=true 才走中档模型，且模型只归纳、不改台账
    llm_info: Dict[str, Any] = {"ok": False, "reason": "未启用（默认 0 token）"}
    if params.get("llm"):
        llm_info = _polish(md, params, client)
        if llm_info.get("ok"):
            md = md.rstrip() + ("\n\n## 模型归纳（中档模型 · logger 档）\n\n"
                                + llm_info["text"] + "\n")
        else:
            md = md.rstrip() + (f"\n\n> 模型归纳未完成：{llm_info.get('reason')}"
                                "（台账与日志不受影响）\n")
    with open(paths["log"], "w", encoding="utf-8") as fh:
        fh.write(md)

    summary = {
        "ok": True,
        "degraded": False,
        "run_id": run_id,
        "counts": {"new": len(merged["new"]), "seen": len(merged["seen"]),
                   "reopened": len(merged["reopened"]), "closed": len(closed),
                   "open": len(open_items), "total": len(items)},
        "by_category": {c: sum(1 for i in items if i.get("category") == c) for c in CATEGORIES},
        "files": {k: v for k, v in paths.items() if v},
        "map": map_info,
        "llm": llm_info,
        "next_actions": [i.get("next_action") or i.get("subject") for i in open_items[:5]],
        "items": [{k: i.get(k) for k in ("id", "category", "subject", "priority",
                                         "status", "seen", "step")}
                  for i in open_items[:_RETURN_ITEMS]],
        "markdown": md,
    }
    return summary


def status(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """只看台账：未解决清单与统计（不写任何文件）。"""
    params = params or {}
    path = _backlog_path(params)
    backlog = _load_backlog(path)
    items = backlog["items"]
    open_items = _sorted_open(items)
    return {
        "ok": True, "backlog": path,
        "counts": {"total": len(items), "open": len(open_items),
                   "closed": len(items) - len(open_items)},
        "by_category": {c: sum(1 for i in open_items if i.get("category") == c)
                        for c in CATEGORIES},
        "items": [{k: i.get(k) for k in ("id", "category", "subject", "priority",
                                         "seen", "first_seen", "last_seen", "next_action")}
                  for i in open_items[:_RETURN_ITEMS]],
    }


def resolve(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """显式关单：数据补齐 / 开发完成 / 优化落地后，把旧账标成 closed。"""
    params = params or {}
    path = _backlog_path(params)
    backlog = _load_backlog(path)
    ids = params.get("ids") or params.get("id") or []
    if isinstance(ids, str):
        ids = [ids]
    subjects = params.get("subjects") or params.get("subject") or []
    if isinstance(subjects, str):
        subjects = [subjects]
    closed = _close(backlog, ids, subjects, params.get("by") or "resolve", _now())
    _save_backlog(path, backlog)
    return {"ok": bool(closed), "closed": len(closed),
            "ids": [i.get("id") for i in closed],
            "reason": "" if closed else "没有匹配到未解决的条目（检查 id / subject）"}


def run_action(action: str, params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None,
               client: Any = None) -> Dict[str, Any]:
    if action == "record":
        return record(params, ctx, client=client)
    if action == "status":
        return status(params, ctx)
    if action == "resolve":
        return resolve(params, ctx)
    raise ValueError(f"logger 不支持的动作：{action}")


def register(runtime: Any) -> None:
    """把日志官挂到 Agent 上：`multi-agent project agent --name logger`。

    只注册命令处理器（Hub 以 capability/action 派活）；不绑模型会话。
    """
    client = getattr(runtime, "client", None)
    runtime.add_handler("logger", "record", lambda p, c: record(p, c, client=client))
    runtime.add_handler("logger", "status", lambda p, c: status(p, c))
    runtime.add_handler("logger", "resolve", lambda p, c: resolve(p, c))