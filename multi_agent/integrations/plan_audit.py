"""规划草图裁决（plan_audit）：**草图不过审，就派不出去**。

为什么要有这一层
----------------
框架原本只有末端审计（`integrations/audit.py`：报告写完再查口径/占位/日期），
以及 `supervisor/assign` 派工单上一串自由文本的 `acceptance`。问题是：

    · 拆歪了的任务，执行者会**高效地**做错，末端审计只能发现「不对」，变不成「对」；
    · `acceptance` 是自然语言，机器判不了，于是「能不能验收」这件事本身没人验；
    · 审计只有 pass/warn/fail 三值，**判不了的情况会被压成 warn 放过去**。

这一层把裁决挪到派单之前，并且把「反对意见」变成随交付物一起出去的留痕：

    Supervisor 出草图 ──► plan_audit/gate 逐项裁决 ──► 冻结契约 ──► 才能派单
                              │
                              ├─ 每个子任务至少一条可机器判定的判据（断言/比对/评分）
                              ├─ 判不了 → UNDETERMINED + 置信度，**不默认放行**
                              ├─ 依赖/接口/不可逆动作 → 一票否决，覆盖也不放
                              └─ 其余可被 Supervisor 覆盖，但异议原文 + 覆盖理由进台账

四个判定值（没有第五个）
------------------------
    FEASIBLE                  能做，且每条判据都能机器判定
    FEASIBLE_WITH_CONDITION   能做，但有前置条件；条件写进冻结契约
    INFEASIBLE                现有能力/依赖/口径下做不了
    UNDETERMINED              审计自己判不了（标准模糊、置信度不够）——必须显式暴露

三种放行路径（报告里不许混写「已通过」）
--------------------------------------
    cleared / cleared_with_condition / overridden；未放行的是 blocked。
    overridden 的子任务带 known_risk，且**置信度上限 = 审计当初给的置信度**——
    争议点没被解决，只是被越过，所以最终交付状态降成 PASS_WITH_RISK。

零 token：本模块全是规则，不调模型。要模型参与的是「评分型判据」的打分那一端，
那属于执行期验收，不在这里。
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import plan_profiles
from .plan_profiles import PlanProfile, finding

#: 重规划上限：同一草图链最多两轮，第三轮升级，不许死循环
MAX_REPLAN_ROUNDS = 2

VERDICTS = ("FEASIBLE", "FEASIBLE_WITH_CONDITION", "INFEASIBLE", "UNDETERMINED")
DISPOSITIONS = ("cleared", "cleared_with_condition", "overridden", "blocked")
CRITERION_KINDS = ("assert", "compare", "score")

#: 判据类型的固有置信度：断言/比对是程序判定，评分型依赖 rubric，天然低一档
_KIND_CONFIDENCE = {"assert": 0.9, "compare": 0.85, "score": 0.6}


# ───────────────────────────────────────────────────────────── 基础工具
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# 冻结件签名：gate 由本进程（或配置了同一密钥的进程）签发，派单方只能校验。
# 只靠明文 fingerprint 是自证——调用方可以自己算一份指纹再填 frozen=True。
# 跨进程部署时用环境变量共享密钥；未配置则为进程内随机密钥（gate/assign
# 在同一条 flow 的同一进程里跑时足够）。
GATE_KEY_ENV = "MULTI_AGENT_PLAN_GATE_KEY"
_PROCESS_GATE_KEY = secrets.token_bytes(32)


def _gate_key() -> bytes:
    raw = os.environ.get(GATE_KEY_ENV)
    if raw:
        return hashlib.sha256(raw.encode("utf-8")).digest()
    return _PROCESS_GATE_KEY


def _gate_body(record: Dict[str, Any]) -> str:
    """签名只覆盖闸门真正消费的字段；附加元数据（日志/耗时）不参与。"""
    return canonical({
        "fingerprint": record.get("fingerprint"),
        "frozen": record.get("frozen"),
        "round": record.get("round"),
        "profile": record.get("profile"),
        "delivery_status": record.get("delivery_status"),
        "contract": record.get("contract"),
    })


def _sign_gate(record: Dict[str, Any]) -> Dict[str, Any]:
    sig = hmac.new(_gate_key(), _gate_body(record).encode("utf-8"),
                   hashlib.sha256).hexdigest()
    record = dict(record)
    record["gate_sig"] = sig
    return record


def verify_gate_signature(record: Dict[str, Any]) -> bool:
    """冻结件是否由 plan_audit 签发且未被篡改（伪造 frozen/contract 一律为假）。"""
    if not isinstance(record, dict):
        return False
    sig = record.get("gate_sig")
    if not isinstance(sig, str) or not sig:
        return False
    expect = hmac.new(_gate_key(), _gate_body(record).encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expect)


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


# ───────────────────────────────────────────────────────────── 判据
def normalize_criterion(raw: Any, task_id: str, index: int,
                        source: str = "draft") -> Dict[str, Any]:
    """把一条验收标准规整成判据。

    三种可机器判定的写法：
      · assert  ：`check`（内置检查名）或 `command`（能跑的命令），布尔结论
      · compare ：`baseline`（基准）+ 可选 `tolerance`，结构化 diff
      · score   ：`rubric` + 数值 `threshold`，**必须带置信度**，低了判 UNDETERMINED

    只写一句自然语言（如「接口要对齐」）→ kind=unstructured，**不可机器判定**。
    这不是「没有标准」，而是「有标准但验不了」，所以判 UNDETERMINED 而不是 INFEASIBLE。
    """
    cid = f"{task_id}#c{index + 1}"
    if isinstance(raw, str):
        return {"id": cid, "kind": "unstructured", "statement": raw.strip(),
                "source": source}
    if not isinstance(raw, dict):
        return {"id": cid, "kind": "unstructured", "statement": str(raw),
                "source": source}
    kind = str(raw.get("kind") or "unstructured").strip().lower()
    out = {"id": str(raw.get("id") or cid), "kind": kind,
           "statement": str(raw.get("statement") or raw.get("desc") or "").strip(),
           "source": str(raw.get("source") or source)}
    for key in ("check", "command", "expr", "baseline", "tolerance", "rubric",
                "threshold", "layer", "min"):
        if key in raw:
            out[key] = raw[key]
    if kind in _KIND_CONFIDENCE:
        conf = raw.get("confidence")
        out["confidence"] = float(conf) if isinstance(conf, (int, float)) \
            else _KIND_CONFIDENCE[kind]
    return out


def judge_criterion(crit: Dict[str, Any], profile: PlanProfile
                    ) -> Tuple[bool, float, List[Dict[str, Any]]]:
    """这条判据能不能机器判？返回 (可判定, 置信度, 发现)。"""
    kind = crit.get("kind")
    cid = crit.get("id") or "?"
    if kind == "assert":
        if crit.get("check") or crit.get("command"):
            return True, float(crit.get("confidence", 0.9)), []
        return False, 0.3, [finding(
            "criterion_spec_missing", "warn",
            f"断言型判据 {cid} 没有 check/command，跑不起来", where=cid)]
    if kind == "compare":
        if crit.get("baseline") not in (None, "", [], {}):
            return True, float(crit.get("confidence", 0.85)), []
        return False, 0.3, [finding(
            "criterion_spec_missing", "warn", f"比对型判据 {cid} 没有 baseline",
            where=cid)]
    if kind == "score":
        if not crit.get("rubric") or not isinstance(crit.get("threshold"), (int, float)):
            return False, 0.3, [finding(
                "criterion_spec_missing", "warn",
                f"评分型判据 {cid} 缺 rubric 或数值 threshold", where=cid)]
        conf = float(crit.get("confidence", 0.6))
        if conf < profile.min_confidence:
            return False, conf, [finding(
                "low_confidence", "warn",
                f"评分型判据 {cid} 置信度 {conf:.2f} < {profile.min_confidence:.2f}，"
                "判不了就明说，不默认放行", where=cid,
                evidence={"confidence": conf})]
        return True, conf, []
    return False, 0.2, [finding(
        "acceptance_unjudgable", "warn",
        f"判据 {cid} 是自然语言，机器判不了：{crit.get('statement') or '(空)'}",
        where=cid)]


# ───────────────────────────────────────────────────────────── 草图
def normalize_draft(payload: Any) -> Dict[str, Any]:
    """吃三种上游形状：显式 `items` / 派单 `workstreams` / ChainScope 的 `cards`。

    归一后每个子任务都有：task_id / capability / action / intent / depends_on /
    inputs / outputs / acceptance。缺的不猜，留给裁决去拒。
    """
    if not isinstance(payload, dict):
        return {"version": "", "items": [], "error": "草图不是对象"}
    raw_items = payload.get("items") or payload.get("workstreams") \
        or payload.get("cards") or []
    items: List[Dict[str, Any]] = []
    for i, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            continue
        cap = str(raw.get("capability") or "")
        layer = str(raw.get("layer") or "")
        task_id = str(raw.get("task_id") or raw.get("id") or raw.get("workstream")
                      or (f"{cap}_{layer}" if cap else f"task-{i + 1}"))
        item = {
            "task_id": task_id,
            "capability": cap,
            "action": str(raw.get("action") or ("research" if layer else "")),
            "intent": str(raw.get("intent") or raw.get("title") or raw.get("name") or ""),
            "depends_on": [str(d) for d in _as_list(raw.get("depends_on"))],
            "inputs": raw.get("inputs") if isinstance(raw.get("inputs"), dict) else {},
            "outputs": _as_list(raw.get("outputs")),
            "acceptance": _as_list(raw.get("acceptance") or raw.get("criteria")),
            "layer": layer,
            "fields": raw.get("fields") or [],
            "irreversible": bool(raw.get("irreversible")),
            "destructive": bool(raw.get("destructive")),
            "approval": raw.get("approval"),
        }
        items.append(item)
    return {"version": str(payload.get("version") or payload.get("chain") or ""),
            "items": items, "error": ""}


def fingerprint(draft: Dict[str, Any]) -> str:
    """草图指纹：只算「派单契约」相关字段，正文措辞变了不算改版。"""
    keys = ("task_id", "capability", "action", "depends_on", "inputs", "outputs",
            "acceptance")
    body = [{k: it.get(k) for k in keys} for it in draft.get("items") or []]
    return _sha(canonical(body))[:16]


# ───────────────────────────────────────────────────────────── 图检查
def check_graph(items: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """依赖闭合：边指向不存在的任务、自依赖、成环——都是一票否决。"""
    ids = [it["task_id"] for it in items]
    known = set(ids)
    out: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
    for it in items:
        tid = it["task_id"]
        for dep in it["depends_on"]:
            if dep == tid:
                out[tid].append(finding("self_dependency", "error", f"{tid} 依赖自己",
                                        blocking=True, overridable=False))
            elif dep not in known:
                out[tid].append(finding("dependency_missing", "error",
                                        f"{tid} 依赖的上游 `{dep}` 不在草图里",
                                        evidence={"dep": dep}, blocking=True,
                                        overridable=False))
    # 拓扑扫一遍，剩下的就是环
    done: set = set()
    for _ in range(len(ids) + 1):
        progressed = False
        for it in items:
            tid = it["task_id"]
            if tid in done:
                continue
            if all(d in done for d in it["depends_on"] if d in known and d != tid):
                done.add(tid)
                progressed = True
        if not progressed:
            break
    for tid in ids:
        if tid not in done and not any(f["code"] == "self_dependency" for f in out[tid]):
            out[tid].append(finding("dependency_cycle", "error",
                                    f"{tid} 处在依赖环里，DAG 跑不起来",
                                    blocking=True, overridable=False))
    return out


def check_interfaces(items: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """接口对齐：上游声明了 outputs，下游要的字段就必须在里面。

    上游没声明 outputs → 只提示「接口未声明」（可覆盖，因为可能是真的还没拆细）；
    声明了却对不上 → 一票否决，程序员之间对不上九成是这里。
    """
    by_id = {it["task_id"]: it for it in items}
    out: Dict[str, List[Dict[str, Any]]] = {it["task_id"]: [] for it in items}
    for it in items:
        for ref in _as_list((it.get("inputs") or {}).get("from")):
            if not isinstance(ref, dict):
                continue
            up = str(ref.get("task") or ref.get("from") or "")
            field = str(ref.get("field") or "")
            upstream = by_id.get(up)
            if upstream is None or not field:
                continue
            declared = [str(x) for x in upstream.get("outputs") or []]
            if not declared:
                out[it["task_id"]].append(finding(
                    "interface_undeclared", "warn",
                    f"上游 `{up}` 没声明 outputs，`{field}` 是否对得上无法判定",
                    evidence={"upstream": up, "field": field}))
            elif field not in declared:
                out[it["task_id"]].append(finding(
                    "interface_mismatch", "error",
                    f"下游要 `{up}.{field}`，但上游只声明了 {declared}",
                    evidence={"upstream": up, "field": field, "declared": declared},
                    blocking=True, overridable=False))
    return out


# ───────────────────────────────────────────────────────────── 逐项裁决
def judge_item(item: Dict[str, Any], profile: PlanProfile,
               graph: Dict[str, List[Dict[str, Any]]],
               interfaces: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    tid = item["task_id"]
    findings: List[Dict[str, Any]] = []
    if not item.get("capability"):
        findings.append(finding("capability_missing", "error",
                                f"{tid} 没有 capability，框架按 capability+action 路由，派不出去",
                                blocking=True, overridable=False))
    findings += graph.get(tid) or []
    findings += interfaces.get(tid) or []
    findings += profile.check_item(item)
    if (item.get("irreversible") or item.get("action") in profile.irreversible_actions) \
            and not item.get("approval"):
        findings.append(finding("irreversible_unapproved", "error",
                                f"{tid} 是不可逆动作（{item.get('action')}）且没有 approval",
                                blocking=True, overridable=False))

    raw_accept = list(item.get("acceptance") or [])
    source = "draft"
    if not raw_accept:
        raw_accept = profile.default_criteria(item)
        source = "profile_default"
    criteria = [normalize_criterion(raw, tid, i, source) for i, raw in enumerate(raw_accept)]
    if not criteria:
        findings.append(finding(
            "acceptance_missing", "error",
            f"{tid} 没有任何验收标准，且 {profile.name} 口径也给不出默认判据——不能派单",
            blocking=True, overridable=False))
        return {"task_id": tid, "verdict": "INFEASIBLE", "confidence": 0.95,
                "criteria": [], "conditions": [], "findings": findings,
                "machine_criteria": 0}

    machine = 0
    confidences: List[float] = []
    # 判不了的不止判据：上游没声明 outputs，接口对不对就无人可判——同样算 UNDETERMINED
    undetermined = any(f["code"] == "interface_undeclared" for f in findings)
    for crit in criteria:
        ok, conf, extra = judge_criterion(crit, profile)
        crit["machine_judgable"] = ok
        crit["confidence"] = conf
        findings += extra
        confidences.append(conf)
        if ok:
            machine += 1
        else:
            undetermined = True

    hard = [f for f in findings if f.get("blocking")]
    conditions = list(profile.conditions(item))
    confidence = round(min(confidences) if confidences else 0.2, 3)
    if hard:
        verdict = "INFEASIBLE"
        confidence = max(confidence, 0.9)   # 结构性错误是确定的，不是"怀疑"
    elif undetermined:
        verdict = "UNDETERMINED"
    elif conditions:
        verdict = "FEASIBLE_WITH_CONDITION"
    else:
        verdict = "FEASIBLE"
    return {"task_id": tid, "verdict": verdict, "confidence": confidence,
            "criteria": criteria, "conditions": conditions, "findings": findings,
            "machine_criteria": machine}


def _override_map(overrides: Any) -> Dict[str, Dict[str, Any]]:
    if isinstance(overrides, dict):
        return {str(k): (v if isinstance(v, dict) else {"reason": str(v)})
                for k, v in overrides.items()}
    out: Dict[str, Dict[str, Any]] = {}
    for entry in _as_list(overrides):
        if isinstance(entry, dict) and (entry.get("task_id") or entry.get("id")):
            out[str(entry.get("task_id") or entry.get("id"))] = entry
    return out


# ───────────────────────────────────────────────────────────── 台账（只追加）
class Ledger:
    """异议与裁决台账：**只追加，不改写**。

    每条带 `prev_hash` + `hash`，谁改了历史，链条立刻对不上。
    Supervisor 覆盖审计结论时，是在原异议上**追加** `override` 字段的**新条目**，
    原异议的 statement 一个字不动——会议纪要里异议进记录，决议照样生效。
    """

    def __init__(self, entries: Optional[Iterable[Dict[str, Any]]] = None):
        self.entries: List[Dict[str, Any]] = [copy.deepcopy(e) for e in (entries or [])]

    def append(self, kind: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        prev = self.entries[-1]["hash"] if self.entries else ""
        body = {"kind": kind, "ts": _now(), "prev_hash": prev, **copy.deepcopy(payload)}
        body["hash"] = _sha(canonical(body))
        self.entries.append(body)
        return copy.deepcopy(body)

    def verify(self) -> bool:
        prev = ""
        for entry in self.entries:
            if entry.get("prev_hash") != prev:
                return False
            body = {k: v for k, v in entry.items() if k != "hash"}
            if _sha(canonical(body)) != entry.get("hash"):
                return False
            prev = entry.get("hash") or ""
        return True

    def of_kind(self, kind: str) -> List[Dict[str, Any]]:
        return [copy.deepcopy(e) for e in self.entries if e.get("kind") == kind]

    @staticmethod
    def _rechain(entries: Sequence[Dict[str, Any]], prev: str) -> List[Dict[str, Any]]:
        """把一段自带哈希链的条目接到新的 prev 上，重算 hash。"""
        out: List[Dict[str, Any]] = []
        for raw in entries:
            body = {k: copy.deepcopy(v) for k, v in raw.items()
                    if k not in ("hash", "prev_hash")}
            body["prev_hash"] = prev
            body["hash"] = _sha(canonical(body))
            out.append(body)
            prev = body["hash"]
        return out

    def save(self, path: Any) -> str:
        """并发安全落盘：文件锁 + 读盘尾 + 重链 + 原子替换。

        两个 gate 从同一份旧台账起链时，直接 `write_text` 会让后写者覆盖先写者
        （且两份链各自自洽，verify() 仍为 True）。这里在锁内重读磁盘、把本次
        新增的尾部重新接到盘尾哈希上，保证「只追加」在并发下也成立。
        """
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        lock_path = p.with_name(p.name + ".lock")
        with open(lock_path, "a+") as lock:
            try:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError):  # Windows / 无 flock 时退化为单写者假设
                fcntl = None  # type: ignore[assignment]
            try:
                disk = Ledger.load(p) if p.exists() else Ledger()
                merged = self._merge(disk.entries, self.entries)
                tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
                tmp.write_text(canonical(merged), encoding="utf-8")
                os.replace(tmp, p)
                self.entries = merged
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        return str(p)

    @classmethod
    def _merge(cls, disk: Sequence[Dict[str, Any]],
               mine: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """保留盘上已有条目；只把本次真正新增的尾部重链后接上。"""
        if not disk:
            return list(mine)
        n = 0
        while n < len(disk) and n < len(mine) \
                and disk[n].get("hash") == mine[n].get("hash"):
            n += 1
        if n == len(disk):
            return list(mine)          # 盘尾是本次内容的前缀：本次更新，保留本次
        if n == len(mine):
            return list(disk)          # 本次内容已被别的进程落盘：以盘为准
        return list(disk) + cls._rechain(mine[n:], str(disk[-1].get("hash") or ""))

    @classmethod
    def load(cls, path: Any) -> "Ledger":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls(data if isinstance(data, list) else [])


# ───────────────────────────────────────────────────────────── 主入口
def gate(draft_payload: Any, profile: Any = "default", *, overrides: Any = None,
         round_no: int = 1, previous: Optional[Dict[str, Any]] = None,
         ledger: Optional[Ledger] = None, out_dir: Any = None) -> Dict[str, Any]:
    """对一份草图逐项裁决，能冻结才给 `contract`。

    参数：
      profile    口径名（未知名字落 default 并标注）或 PlanProfile 实例
      overrides  Supervisor 的覆盖决定：[{task_id, by, reason}]，**by/reason 缺一无效**
      round_no   第几轮规划；超过 MAX_REPLAN_ROUNDS 直接升级，不再让规划者自己改
      previous   上一版裁决记录：草图一变，旧结论标 superseded，**不沿用旧签字**
      out_dir    给了就落 plan_audit.json + plan_audit.md（机器读 + 人读两份）
    """
    prof = profile if isinstance(profile, PlanProfile) else plan_profiles.get(profile)
    requested = profile if isinstance(profile, str) else getattr(profile, "name", "default")
    draft = normalize_draft(draft_payload)
    items = draft["items"]
    fp = fingerprint(draft)
    graph = check_graph(items)
    interfaces = check_interfaces(items)
    verdicts = [judge_item(it, prof, graph, interfaces) for it in items]
    ov = _override_map(overrides)
    ledger = ledger or Ledger()

    dispositions: List[Dict[str, Any]] = []
    dissent: List[Dict[str, Any]] = []
    blocked_by_profile = not prof.allow_override
    for v in verdicts:
        tid = v["task_id"]
        verdict = v["verdict"]
        if verdict == "FEASIBLE":
            disposition, known_risk, unverified = "cleared", False, False
        elif verdict == "FEASIBLE_WITH_CONDITION":
            disposition, known_risk, unverified = "cleared_with_condition", False, False
        else:
            disposition, known_risk, unverified = "blocked", True, verdict == "UNDETERMINED"
            hard_codes = [f["code"] for f in v["findings"] if f.get("blocking")]
            veto = [c for c in hard_codes if c in prof.non_overridable_codes]
            decision = ov.get(tid)
            if decision is not None and not veto and not blocked_by_profile:
                by = str(decision.get("by") or "").strip()
                reason = str(decision.get("reason") or "").strip()
                if by and reason:
                    disposition = "overridden"
                    v["override"] = {"by": by, "reason": reason, "ts": _now()}
                else:
                    v["findings"].append(finding(
                        "override_invalid", "error",
                        f"{tid} 的覆盖决定缺 by 或 reason，覆盖无效，仍然拒派"))
            elif decision is not None and veto:
                v["findings"].append(finding(
                    "override_vetoed", "error",
                    f"{tid} 命中一票否决 {veto}，Supervisor 无权覆盖", evidence={"veto": veto}))
        dispositions.append({"task_id": tid, "verdict": verdict,
                             "disposition": disposition, "known_risk": known_risk,
                             "unverified": unverified,
                             "confidence_cap": v["confidence"] if disposition == "overridden"
                             else None})
        if verdict in ("INFEASIBLE", "UNDETERMINED"):
            for f in v["findings"]:
                dissent.append({
                    "task_id": tid, "code": f["code"], "severity": f["severity"],
                    "statement": f["message"],          # 异议原文，不改写
                    "evidence": f.get("evidence") or {},
                    "overridable": bool(f.get("overridable", True)),
                    "auditor": f"plan_audit/{prof.name}",
                    "verdict": verdict, "confidence": v["confidence"],
                    "disposition": disposition,
                    "override": v.get("override"),
                    "ts": _now(),
                })

    by_tid = {d["task_id"]: d for d in dispositions}
    total = len(verdicts)
    frozen = bool(total) and all(d["disposition"] != "blocked" for d in dispositions)
    escalated = False
    if round_no > MAX_REPLAN_ROUNDS:
        frozen = False
        escalated = True
    overridden = [d for d in dispositions if d["disposition"] == "overridden"]
    undetermined = [v for v in verdicts if v["verdict"] == "UNDETERMINED"]
    machine_total = sum(v["machine_criteria"] for v in verdicts)
    criteria_total = sum(len(v["criteria"]) for v in verdicts)
    covered = sum(1 for v in verdicts if v["machine_criteria"] > 0)

    contract = None
    if frozen:
        by_item = {it["task_id"]: it for it in items}
        contract = {
            "fingerprint": fp, "profile": prof.name, "round": round_no,
            "frozen_at": _now(),
            "items": [{
                "task_id": v["task_id"],
                "capability": by_item[v["task_id"]]["capability"],
                "action": by_item[v["task_id"]]["action"],
                "depends_on": by_item[v["task_id"]]["depends_on"],
                "inputs": by_item[v["task_id"]]["inputs"],
                "outputs": by_item[v["task_id"]]["outputs"],
                "layer": by_item[v["task_id"]]["layer"],
                "fields": by_item[v["task_id"]]["fields"],
                "criteria": v["criteria"], "conditions": v["conditions"],
                "disposition": by_tid[v["task_id"]]["disposition"],
                "known_risk": by_tid[v["task_id"]]["known_risk"],
                "unverified": by_tid[v["task_id"]]["unverified"],
                "confidence_cap": by_tid[v["task_id"]]["confidence_cap"],
            } for v in verdicts],
        }

    record: Dict[str, Any] = {
        "ok": frozen, "frozen": frozen, "profile": prof.name,
        "profile_requested": requested,
        "profile_fallback": bool(isinstance(requested, str) and requested
                                 and requested != prof.name),
        "fingerprint": fp, "round": round_no, "ts": _now(),
        "delivery_status": ("BLOCKED" if not frozen else
                            "PASS_WITH_RISK" if overridden else "PASS"),
        "verdicts": verdicts, "dispositions": dispositions,
        "dissent": dissent, "contract": contract,
        "escalated": escalated,
        "reason": ("" if frozen else
                   f"超过 {MAX_REPLAN_ROUNDS} 轮重规划上限，升级处理" if escalated else
                   "存在未放行子任务：" + ", ".join(
                       d["task_id"] for d in dispositions if d["disposition"] == "blocked")),
        "summary": {
            "total": total,
            "by_verdict": {k: sum(1 for v in verdicts if v["verdict"] == k)
                           for k in VERDICTS},
            "by_disposition": {k: sum(1 for d in dispositions if d["disposition"] == k)
                               for k in DISPOSITIONS},
            "criteria_total": criteria_total, "criteria_machine": machine_total,
            "criteria_coverage": round(covered / total, 3) if total else 0.0,
            "override_rate": round(len(overridden) / total, 3) if total else 0.0,
            "undetermined_rate": round(len(undetermined) / total, 3) if total else 0.0,
            "overridden": [d["task_id"] for d in overridden],
            "undetermined": [v["task_id"] for v in undetermined],
            "unverified": [d["task_id"] for d in dispositions if d["unverified"]],
            "conditions": sorted({c for v in verdicts for c in v["conditions"]}),
        },
    }
    if draft.get("error"):
        record["ok"] = record["frozen"] = False
        record["reason"] = draft["error"]
    if previous and previous.get("fingerprint") and previous["fingerprint"] != fp:
        # 草图改了：旧裁决全部作废，但**留痕**，能看出问题是被解决还是被绕过
        record["supersedes"] = {"fingerprint": previous["fingerprint"],
                                "frozen": bool(previous.get("frozen")),
                                "dissent": len(previous.get("dissent") or [])}
        ledger.append("superseded", {"fingerprint": previous["fingerprint"],
                                     "by": fp, "round": round_no})
    record["superseded"] = False
    for entry in dissent:
        ledger.append("dissent", entry)
    ledger.append("verdict", {"fingerprint": fp, "round": round_no, "profile": prof.name,
                              "frozen": frozen, "summary": record["summary"]})
    record["ledger_entries"] = len(ledger.entries)
    # 签发：冻结件带 HMAC，Supervisor 只认签发过的 gate，#126
    record = _sign_gate(record)
    if out_dir:
        persist(record, out_dir, ledger=ledger)
    return record


def verify_frozen(record: Dict[str, Any], draft_payload: Any) -> Dict[str, Any]:
    """派单前复核：这份冻结契约对的是不是**当前这版**草图。改一个字都不算数。

    `#126` 起先验 HMAC：frozen / contract / fingerprint 都是可伪造的自证字段，
    只有 plan_audit 用闸门密钥签发过的记录才受理。签名覆盖 `_gate_body`
    列出的字段；`gate_sig` 缺失、被改、或是调用方自己拼的 → 一律拒派。
    """
    if not verify_gate_signature(record):
        return {"ok": False, "reason": "gate_signature_invalid",
                "message": "冻结件签名无效：plan_gate 必须由 plan_audit 签发，"
                           "调用方自填 frozen/contract/fingerprint 不受理"}
    fp = fingerprint(normalize_draft(draft_payload))
    if not record.get("frozen"):
        return {"ok": False, "reason": "草图未冻结，拒派"}
    if record.get("fingerprint") != fp:
        return {"ok": False, "reason": "draft_changed",
                "message": "草图已改版，旧裁决与旧冻结全部失效，必须重审",
                "expected": record.get("fingerprint"), "actual": fp}
    return {"ok": True, "fingerprint": fp}


def persist(record: Dict[str, Any], out_dir: Any,
            ledger: Optional[Ledger] = None) -> Dict[str, str]:
    """规划报告是交付物：机器读 plan_audit.json + 人读 plan_audit.md，两份都落。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {"json": str(out / "plan_audit.json"), "markdown": str(out / "plan_audit.md")}
    Path(paths["json"]).write_text(json.dumps(record, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    Path(paths["markdown"]).write_text(section(record), encoding="utf-8")
    if ledger is not None:
        paths["ledger"] = ledger.save(out / "plan_audit_ledger.json")
    return paths


# ───────────────────────────────────────────────────────────── 规划报告
_ICON = {"FEASIBLE": "✅", "FEASIBLE_WITH_CONDITION": "🟡",
         "INFEASIBLE": "❌", "UNDETERMINED": "❓"}


def section(record: Dict[str, Any]) -> str:
    """规划与审计章节，六节固定顺序。分歧摘要必须第二，不许埋在后面。"""
    s = record.get("summary") or {}
    lines = ["## 规划与审计（派单前裁决）", "",
             f"- 交付状态：**{record.get('delivery_status')}**"
             f"（profile=`{record.get('profile')}`，草图指纹 `{record.get('fingerprint')}`，"
             f"第 {record.get('round')} 轮）",
             f"- 冻结契约：{'已冻结，可派单' if record.get('frozen') else '**未冻结，拒派**'}",
             ]
    if record.get("profile_fallback"):
        lines.append(f"- ⚠️ 口径 `{record.get('profile_requested')}` 未注册，"
                     "已落 default 兜底（不代表该技能已接入）")
    if record.get("reason"):
        lines.append(f"- 说明：{record['reason']}")

    lines += ["", "### 分歧摘要", "",
              f"- 被 Supervisor 覆盖：**{len(s.get('overridden') or [])}** 项"
              f"（override_rate={s.get('override_rate')}）",
              f"- 审计判不了：**{len(s.get('undetermined') or [])}** 项"
              f"（undetermined_rate={s.get('undetermined_rate')}）",
              f"- 未经验收放行：{s.get('unverified') or '无'}",
              f"- 判据覆盖：{s.get('criteria_machine')}/{s.get('criteria_total')} 条可机器判定，"
              f"子任务覆盖率 {s.get('criteria_coverage')}",
              f"- 前置条件：{s.get('conditions') or '无'}",
              ""]

    lines += ["### 草图与冻结契约", "",
              f"- 版本/指纹：`{record.get('fingerprint')}`；冻结时间："
              f"{(record.get('contract') or {}).get('frozen_at') or '—'}",
              f"- 重规划上限 {MAX_REPLAN_ROUNDS} 轮；本轮第 {record.get('round')} 轮",
              ""]
    if record.get("supersedes"):
        sup = record["supersedes"]
        lines += [f"- 本草图取代旧版 `{sup.get('fingerprint')}`：旧裁决与旧异议"
                  f"（{sup.get('dissent')} 条）已失效但保留台账，不沿用旧签字", ""]

    lines += ["### 逐项裁决", "",
              "| 子任务 | 审计结论 | 置信度 | 放行方式 | 判据(可机器判/总) | 前置条件 |",
              "|---|---|---|---|---|---|"]
    disp = {d["task_id"]: d for d in record.get("dispositions") or []}
    for v in record.get("verdicts") or []:
        d = disp.get(v["task_id"], {})
        lines.append(
            f"| {v['task_id']} | {_ICON.get(v['verdict'], '')} {v['verdict']} "
            f"| {v['confidence']} | {d.get('disposition')} "
            f"| {v['machine_criteria']}/{len(v.get('criteria') or [])} "
            f"| {'；'.join(v.get('conditions') or []) or '—'} |")
    lines.append("")

    lines += ["### 反对意见留痕（原文，不可编辑）", ""]
    dissent = record.get("dissent") or []
    if not dissent:
        lines += ["本次草图没有异议。", ""]
    for d in dissent:
        lines.append(f"- **{d['task_id']}** `{d['code']}`（{d['severity']}，"
                     f"置信度 {d['confidence']}，{'可覆盖' if d['overridable'] else '一票否决'}）")
        lines.append(f"  - 审计原话：{d['statement']}")
        if d.get("evidence"):
            lines.append(f"  - 证据：`{canonical(d['evidence'])}`")
        if d.get("override"):
            ov = d["override"]
            lines.append(f"  - 处置：**被覆盖** —— {ov.get('by')}：{ov.get('reason')}"
                         f"（{ov.get('ts')}）；该子任务带 known_risk，"
                         "最终交付降级为 PASS_WITH_RISK")
        else:
            lines.append(f"  - 处置：{d['disposition']}（未放行即拒派）")
    lines.append("")

    risk = s.get("overridden") or []
    # 3.12 以前 f-string 表达式不能跨行，先拼好再插值
    residual = ("、".join(risk) + " 在被反对的情况下强行派单，争议点未解决，"
                "相关结论置信度不得高于审计原值") if risk else "无"
    lines += ["### 重规划与残余风险", "",
              f"- 重规划轮次：{record.get('round')} / {MAX_REPLAN_ROUNDS}"
              + ("，**已升级**" if record.get("escalated") else ""),
              f"- 残余风险：{residual}",
              f"- 台账条目：{record.get('ledger_entries')}（append-only，带哈希链）",
              ""]
    return "\n".join(lines)


# ───────────────────────────────────────────────────────────── 动作/注册
def run_action(action: str, params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
               ) -> Dict[str, Any]:
    """动作执行体：纯函数，单测可直调（不经 Hub）。零 token。"""
    params = params or {}
    if action == "gate":
        draft = params.get("draft") or params.get("plan") or params.get("target") or {}
        led = Ledger.load(params["ledger"]) if params.get("ledger") else None
        return gate(draft, params.get("profile") or params.get("project") or "default",
                    overrides=params.get("overrides"),
                    round_no=int(params.get("round") or 1),
                    previous=params.get("previous"), ledger=led,
                    out_dir=params.get("out_dir"))
    if action == "verify":
        out = verify_frozen(params.get("record") or {}, params.get("draft") or {})
        record = params.get("record") or {}
        if params.get("ledger") and record.get("ledger_entries") is not None:
            led = Ledger.load(params["ledger"])
            if len(led.entries) < int(record.get("ledger_entries") or 0) or not led.verify():
                out = {"ok": False, "reason": "ledger_mismatch",
                       "message": "台账条目数少于裁决记录或哈希链断裂，异议可能已被覆盖",
                       "entries": len(led.entries),
                       "expected": int(record.get("ledger_entries") or 0)}
        return out
    if action == "report":
        return {"markdown": section(params.get("record") or {}),
                "summary": (params.get("record") or {}).get("summary") or {}}
    if action == "profiles":
        return {"profiles": plan_profiles.names()}
    if action == "accept":
        # 执行期验收：对冻结契约的判据跑检查（plan_accept），四态带证据
        from .plan_accept import accept

        return accept(params.get("record") or params.get("contract") or {},
                      params.get("artifacts") or {}, scores=params.get("scores"))
    if action == "acceptance_report":
        from .plan_accept import acceptance_section

        return {"markdown": acceptance_section(params.get("result") or {})}
    raise ValueError(f"plan_audit 不支持的动作：{action}")


def register(runtime: Any) -> None:
    """把草图裁决挂到 Agent 上。

    `plan_audit` 是独立 capability；同时在 `auditor` 上挂一个 `plan_gate` 别名，
    这样已经只注册了 auditor 的 Agent **不用改启动命令**也能吃这道门。
    """
    for action in ("gate", "verify", "report", "profiles", "accept", "acceptance_report"):
        runtime.add_handler("plan_audit", action,
                            (lambda a: lambda p, c: run_action(a, p, c))(action))
    runtime.add_handler("auditor", "plan_gate", lambda p, c: run_action("gate", p, c))
    runtime.add_handler("auditor", "acceptance", lambda p, c: run_action("accept", p, c))
