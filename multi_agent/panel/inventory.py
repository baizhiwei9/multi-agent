"""面板的「账本」：把 profile（组织关系）+ Hub（真实在跑什么）+ 认领/派活状态合成一份视图。

三份状态各有来源，不能混着算
--------------------------
- **组织关系**来自 profile：谁归谁、挂什么、用哪个模型。要改就改 YAML/overlay。
- **运行态**来自 Hub：`/v1/agents` 谁在线、`/v1/tasks` 谁在忙。Hub 没起就是未知，
  不假装空闲（未知 ≠ 空闲，否则面板会把同一角色派给两个人）。
- **认领/派活**来自本面板的 state 文件：谁把哪个角色领走了、派了哪些活。

认领为什么是原子的
------------------
一个角色就是一个工位。面板与 CLI、多个浏览器标签会同时点，落到「先读后写」的
写法上就会两个人抢到同一席位。所以占用检查与写盘在同一把 `threading.Lock` 里完成，
并顺手核对模型是否可派活（模型空 = 这活派出去也没人干得动）。
"""
from __future__ import annotations

import copy
import base64
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote, urljoin

from .costs import collect_cost
from .profile import Profile, ProfileError, load_profile
from .orchestrate import (build_catalog, dispatchable_catalog, merge_results,
                          split_goal)
from .taskqueue import QueueWorker, TaskQueue
from .teams import discover_teams, sibling_profile_paths
from ..observability.usage_context import scope as usage_scope
from ..observability import usage_store

TERMINAL = ("succeeded", "failed", "cancelled", "expired")
ORCH_TASK_TIMEOUT_S = 1800.0
DSH_AGENT_BASE = os.environ.get("DSH_AGENT_BASE", "http://127.0.0.1:3080").rstrip("/")
DSH_AGENT_PRESETS = {
    "research_lab": "research-harness",
    "balance_ai": "balance-ai",
    "chain_scope": "chain-scope",
    "meeting": "meeting-analy",
    "meeting_analy": "meeting-analy",
    "debate_stock": "debate-stock",
    "sculptor": "",
}


def _now() -> float:
    return time.time()


def _iso(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def _result_summary(result: Any, limit: int = 180) -> str:
    """任务结果的一行摘要，给「角色做了什么」看；不把整份报告塞进页面。"""
    if isinstance(result, dict):
        for key in ("text", "summary", "decision", "markdown", "reason", "error"):
            value = result.get(key)
            if value:
                text = str(value).replace("\n", " ").strip()
                return text[:limit] + ("…" if len(text) > limit else "")
        if "items" in result and isinstance(result["items"], list):
            return f"{len(result['items'])} 项"
        return ""
    if isinstance(result, list):
        return f"{len(result)} 项"
    return str(result or "")[:limit]


_ARTIFACT_SUFFIXES = {
    ".md", ".markdown", ".txt", ".html", ".htm", ".pdf", ".png", ".jpg",
    ".jpeg", ".webp", ".gif", ".csv", ".json", ".xlsx", ".xls", ".docx",
    ".pptx", ".zip",
}


def _artifact_roots() -> List[Path]:
    """允许下载的输出根：工作区以及当前面板工作目录。

    任务返回的文件路径不可信，不能直接拿来做任意文件下载。
    """
    raw = os.environ.get("MULTI_AGENT_ARTIFACT_ROOTS", "").strip()
    candidates: List[str] = raw.split(os.pathsep) if raw else [
        "/data/dsh/home/.dsh-qqbot/workspace",
        str(Path.cwd()),
    ]
    roots: List[Path] = []
    for value in candidates:
        try:
            path = Path(value).expanduser().resolve()
        except OSError:
            continue
        if path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def _artifact_allowed(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if not resolved.is_file():
        return False
    for root in _artifact_roots():
        if resolved == root or root in resolved.parents:
            return True
    return False


def _walk_artifact_paths(value: Any, prefix: str = "") -> List[tuple[str, Path]]:
    found: List[tuple[str, Path]] = []
    if isinstance(value, str):
        text = value.strip()
        if (len(text) <= 1024 and "\n" not in text
                and Path(text).suffix.lower() in _ARTIFACT_SUFFIXES):
            try:
                path = Path(text).expanduser()
            except OSError:
                path = None
            if path is not None and _artifact_allowed(path):
                found.append((prefix, path.resolve()))
    elif isinstance(value, dict):
        for key, item in value.items():
            found.extend(_walk_artifact_paths(item, f"{prefix}.{key}".strip(".")))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found.extend(_walk_artifact_paths(item, f"{prefix}[{index}]"))
    return found


_CHAIN_ALIASES = {
    "AI 算力链": ("ai算力链", "ai算力", "算力链", "算力", "ai-compute"),
    "人形机器人链": ("人形机器人链", "人形机器人", "机器人链", "humanoid-robot"),
    "游戏产业链": ("游戏产业链", "游戏链", "游戏行业", "游戏", "gaming"),
}

_MEETING_SERIES_ALIASES = {
    "politburo_econ": ("中共中央政治局会议", "中央政治局会议", "政治局会议",
                       "政治局经济会议"),
    "guochanghui": ("国务院常务会议", "国常会"),
    "cewc": ("中央经济工作会议", "经济工作会议"),
    "news_general": ("政策新闻/解读", "政策新闻", "新闻解读"),
}


def _meeting_series_id(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        if text in _MEETING_SERIES_ALIASES:
            return text
        for ident, aliases in _MEETING_SERIES_ALIASES.items():
            if any(alias in text or text in alias for alias in aliases):
                return ident
    return ""


def _cap_tail(capability: Any) -> str:
    return str(capability or "").rsplit("/", 1)[-1]


def _find_node_result(nodes: Dict[str, Dict[str, Any]], tail: str,
                      action: Optional[str] = None) -> Any:
    for node in nodes.values():
        if _cap_tail(node.get("capability")) != tail:
            continue
        if action is not None and str(node.get("action") or "") != action:
            continue
        result = node.get("result")
        if result is not None:
            return result
    return None


def _chain_name_for_plan(nodes: Dict[str, Dict[str, Any]],
                         params: Dict[str, Any], goal: str) -> str:
    scope = _find_node_result(nodes, "chain_orchestrator", "plan")
    if isinstance(scope, dict) and str(scope.get("chain") or "").strip():
        return str(scope["chain"]).strip()
    for key in ("chain", "industry", "target"):
        value = str(params.get(key) or "").strip()
        if value:
            return value
    text = str(goal or "").lower()
    for title, aliases in _CHAIN_ALIASES.items():
        if any(str(alias).lower() in text for alias in aliases):
            return title
    return ""


def _inject_generic_orch_params(nodes: Dict[str, Dict[str, Any]],
                                node: Dict[str, Any], params: Dict[str, Any],
                                goal: str) -> None:
    """给所有部门做通用参数传递。

    - 每个节点都能拿到原始 goal；
    - 上游结果里的顶层字段（如 record/signal/study/facts）自动补到下游缺省入参；
    - 只补空键，不覆盖 planner 或调用方显式写的参数。
    """
    if goal:
        params.setdefault("goal", goal)
    tail = _cap_tail(node.get("capability"))
    if tail.startswith("meeting") and not params.get("series"):
        mapped = _meeting_series_id(params.get("meeting_series"), goal)
        if mapped:
            params["series"] = mapped
    skip = {"ok", "error", "capability", "action", "status", "round", "task_id"}
    # 产业链各层研究员的 facts 必须由各自的证据/检索提供，不能让
    # upstream 的 facts 顺着通用注入串到 midstream/valuation。
    if str(node.get("capability") or "").startswith("chain_scope/"):
        skip.add("facts")
    for other in nodes.values():
        if other is node:
            continue
        result = other.get("result")
        if not isinstance(result, dict):
            continue
        for key, value in result.items():
            if str(key).startswith("_") or key in skip or value is None:
                continue
            params.setdefault(str(key), value)


def _inject_chain_scope_params(nodes: Dict[str, Dict[str, Any]],
                               node: Dict[str, Any], params: Dict[str, Any],
                               goal: str) -> None:
    """把 LLM 的产业链 DAG 接到 AK handler 的真实入参。

    planner 只选 capability/action，并不知道 ``plan`` 依赖上游、研究员要拿任务卡、
    报告官要拿汇总结果。这里只补参数接线，不改 planner 选的节点/动作。
    """
    tail = _cap_tail(node.get("capability"))
    action = str(node.get("action") or "")
    scope = _find_node_result(nodes, "chain_orchestrator", "plan")
    chain = _chain_name_for_plan(nodes, params, goal)

    if tail == "chain_orchestrator" and action == "plan":
        if chain and not params.get("chain"):
            params["chain"] = chain
        # 原生 ChainScope.run 会在开跑前调用 _enrich（DataHub / AK Data）；
        # 面板直接派角色时补这个开关，避免绕过默认补数。
        params.setdefault("auto_enrich", True)
        return

    layers = {
        "chain_upstream": "upstream",
        "chain_midstream": "midstream",
        "chain_downstream": "downstream",
        "chain_valuation": "valuation",
    }
    if tail in layers and action == "research":
        if chain:
            params.setdefault("chain", chain)
        params["layer"] = layers[tail]
        if scope is not None:
            params.setdefault("plan", scope)
            evidence = scope.get("evidence") if isinstance(scope, dict) else None
            if isinstance(evidence, dict):
                facts = evidence.get(f"{layers[tail]}_facts")
                if isinstance(facts, dict) and facts:
                    params["facts"] = facts
        return

    if tail == "calendar" and action == "scan":
        if chain:
            params.setdefault("chain", chain)
        params.setdefault("horizon_days", 60)
        return

    if tail == "plan_audit" and action == "gate":
        if scope is not None:
            params.setdefault("draft", scope)
        params.setdefault("profile", "chain_scope")
        return

    if tail == "chain_synth" and action == "synthesize":
        if chain:
            params.setdefault("chain", chain)
        if scope is not None:
            params.setdefault("plan", scope)
        evidence = scope.get("evidence") if isinstance(scope, dict) else None
        if isinstance(evidence, dict) and evidence.get("companies"):
            params.setdefault("companies", evidence["companies"])
        for dep_id in node.get("depends_on") or []:
            dep = nodes.get(str(dep_id)) or {}
            dep_tail = _cap_tail(dep.get("capability"))
            if dep_tail in layers and dep.get("result") is not None:
                params.setdefault(layers[dep_tail], dep["result"])
            elif dep_tail == "calendar" and dep.get("result") is not None:
                params.setdefault("calendar", dep["result"])
        for dep_tail, key in list(layers.items()) + [("calendar", "calendar")]:
            dep_result = _find_node_result(
                nodes, dep_tail, "scan" if dep_tail == "calendar" else "research")
            if dep_result is not None:
                params.setdefault(key, dep_result)
        return

    if tail == "chain_report" and action == "build":
        synthesis = _find_node_result(nodes, "chain_synth", "synthesize")
        if synthesis is not None:
            params.setdefault("synthesis", synthesis)
        gate_result = _find_node_result(nodes, "plan_audit", "gate")
        if gate_result is not None:
            params.setdefault("plan_audit", gate_result)
        return


class HubProbe:
    """只读探针：拿在线 Agent 与在跑任务。连不上就把 `online=False` 交给上层显示。"""

    def __init__(self, url: str = "", token: str = "", timeout: float = 10.0,
                 offline: bool = False):
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        #: 快照离线导出：不是「没人填 hub.url」，而是「这次故意没探」。
        #: 两者在页面上必须区分，否则会让人以为 Hub 根本没配。
        self.offline = offline

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def _get(self, path: str) -> Dict[str, Any]:
        import urllib.request

        req = urllib.request.Request(self.url + path, method="GET")
        if self.token:
            req.add_header("X-Hub-Token", self.token)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))

    def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        import urllib.request

        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        if self.token:
            req.add_header("X-Hub-Token", self.token)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))

    def snapshot(self) -> Dict[str, Any]:
        if self.offline:
            return {"configured": bool(self.url), "online": False, "offline": True,
                    "agents": [], "tasks": [],
                    "error": "离线导出：本次未探 Hub，运行态未知"}
        if not self.configured:
            return {"configured": False, "online": False, "offline": False,
                    "agents": [], "tasks": [],
                    "error": "未配置 hub.url（面板只看组织关系，不连运行态）"}
        try:
            agents = self._get("/v1/agents").get("agents", [])
            tasks = self._get("/v1/tasks?limit=200").get("tasks", [])
            return {"configured": True, "online": True, "offline": False, "agents": agents,
                    "tasks": tasks, "error": ""}
        except Exception as e:  # 网络类失败不抛给页面，交给上层显「离线」
            return {"configured": True, "online": False, "offline": False, "agents": [], "tasks": [],
                    "error": f"{type(e).__name__}: {e}"}

    def submit(self, capability: str, action: str, params: Dict[str, Any],
               agent_id: str = "", labels: Optional[Dict[str, Any]] = None,
               idempotency_key: str = "", timeout_s: float = 0) -> Dict[str, Any]:
        """提交任务。

        Hub 的 `/v1/tasks` 只认 `labels` 做路由，不认顶层 `agent_id`
        （见 `server._submit`）。把「指定 Agent」放进 labels：AgentRuntime
        注册时已经把 `agent_id` 写进 labels，这样路由才会真的只投给这一台。
        `idempotency_key` 由调用方生成，Hub 按 payload 指纹做幂等去重。
        """
        body: Dict[str, Any] = {"capability": capability, "action": action,
                                "params": params}
        merged = dict(labels or {})
        if agent_id:
            merged["agent_id"] = agent_id
        if merged:
            body["labels"] = merged
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if timeout_s:
            body["timeout_s"] = float(timeout_s)
        return self._post("/v1/tasks", body)

    def task(self, task_id: str) -> Optional[Dict[str, Any]]:
        if not self.configured or self.offline or not task_id:
            return None
        try:
            return self._get("/v1/tasks/" + str(task_id))
        except Exception:
            return None

    def agents(self) -> Optional[List[Dict[str, Any]]]:
        """在线 Agent 清单；没配/连不上返回 None，由调用方决定怎么提示。"""
        if not self.configured or self.offline:
            return None
        try:
            return list(self._get("/v1/agents").get("agents") or [])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def revoke(self, agent_id: str) -> Dict[str, Any]:
        """从 Hub 移除并拉黑一个 Agent；面板删除绑定的后端动作。"""
        if not self.configured or self.offline:
            return {"ok": False, "code": "hub_unavailable",
                    "error": "Hub 未接通，无法移除 Agent"}
        path = "/v1/agents/" + quote(str(agent_id), safe="") + "/revoke"
        res = self._post(path, {})
        return res if isinstance(res, dict) else {"ok": True}


class PanelState:
    """profile + 认领/派活状态 + Hub 快照。线程安全，单进程内存态 + JSON 落盘。"""

    def __init__(self, profile_path: str, state_path: Optional[str] = None,
                 overlay: Optional[str] = None, hub: Optional[HubProbe] = None,
                 queue_enabled: bool = True):
        self.profile_path = str(profile_path)
        self.overlay_path = overlay or ""
        self.profile: Profile = load_profile(profile_path, overlay=overlay)
        hub_cfg = self.profile.hub or {}
        token = ""
        if hub_cfg.get("token_env"):
            token = os.environ.get(str(hub_cfg["token_env"]), "")
        token = token or os.environ.get("MULTI_AGENT_TOKEN", "")
        default_state = Path(self.profile_path).expanduser().with_suffix(".panel_state.json")
        self.state_path = Path(state_path or os.environ.get("MULTI_AGENT_PANEL_STATE")
                               or default_state)
        self._lock = threading.RLock()
        self._claims: Dict[str, Dict[str, Any]] = {}
        self._tasks: List[Dict[str, Any]] = []
        self._orchestrations: Dict[str, Dict[str, Any]] = {}
        self._hub_url = str(hub_cfg.get("url") or "").rstrip("/")
        self._registered_teams: List[str] = []
        self._agent_presets: Dict[str, Dict[str, str]] = {}
        self._agent_commands: Dict[str, Dict[str, str]] = {}
        self._state_error = ""
        self._load_state()
        if hub is not None:
            self.hub = hub
            if getattr(hub, "url", ""):
                self._hub_url = str(hub.url).rstrip("/")
        else:
            self.hub = HubProbe(url=self._hub_url, token=token)
        self.queue: Optional[TaskQueue] = None
        self._queue_error = ""
        self._queue_worker: Optional[QueueWorker] = None
        self._queue_enabled = bool(queue_enabled)
        self._queue_lock = threading.Lock()
        self._queue_generation = 0
        self._queue_owner = "worker-" + uuid.uuid4().hex[:12]
        self._queue_ui_recovered = False
        self._queue_recover_error = ""
        self._init_task_queue()

    def _init_task_queue(self) -> None:
        cfg = dict(self.profile.task_queue or {})
        if not self._queue_enabled:
            return
        if str(cfg.get("backend") or "sqlite") == "sqlite" and not cfg.get("path"):
            # 没显式配置路径时按 state 文件隔离，避免同一目录下多个 profile 共库。
            cfg["path"] = str(self.state_path.with_name(
                self.state_path.stem + ".task_queue.db"))
        try:
            self.queue = TaskQueue(
                cfg, base_dir=str(Path(self.profile_path).expanduser().parent))
        except Exception as e:  # noqa: BLE001
            self._queue_error = f"任务库初始化失败：{type(e).__name__}: {e}"

    # ---------- 持久化 ----------
    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self._claims = dict(raw.get("claims") or {})
        self._tasks = list(raw.get("tasks") or [])
        if raw.get("hub_url"):
            self._hub_url = str(raw["hub_url"]).rstrip("/")
        teams = raw.get("registered_teams") or []
        if isinstance(teams, list):
            self._registered_teams = [str(t) for t in teams if str(t).strip()]
        ap = raw.get("agent_presets") or {}
        if isinstance(ap, dict):
            self._agent_presets = {
                str(tid): {str(aid): str(pid) for aid, pid in (rows or {}).items()
                           if str(aid).strip() and str(pid).strip()}
                for tid, rows in ap.items() if isinstance(rows, dict)
            }
        ac = raw.get("agent_commands") or {}
        if isinstance(ac, dict):
            self._agent_commands = {
                str(tid): {str(aid): str(cmd) for aid, cmd in (rows or {}).items()
                           if str(aid).strip() and str(cmd).strip()}
                for tid, rows in ac.items() if isinstance(rows, dict)
            }
        orchs = raw.get("orchestrations") or {}
        if isinstance(orchs, list):
            self._orchestrations = {
                str(o.get("id")): o for o in orchs
                if isinstance(o, dict) and o.get("id")
            }
        elif isinstance(orchs, dict):
            self._orchestrations = {
                str(k): v for k, v in orchs.items() if isinstance(v, dict)
            }

    def _save_state(self) -> None:
        """落盘：临时文件原子替换；失败重试一次并向上抛，调用方必须回滚内存态。"""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"claims": self._claims, "tasks": self._tasks,
                   "orchestrations": self._orchestrations,
                   "hub_url": self._hub_url,
                   "registered_teams": self._registered_teams,
                   "agent_presets": self._agent_presets,
                   "agent_commands": self._agent_commands}
        data = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        last = None
        for attempt in range(2):
            try:
                tmp.write_text(data, encoding="utf-8")
                tmp.replace(self.state_path)
                self._state_error = ""
                return
            except OSError as e:
                last = e
                if attempt == 0:
                    time.sleep(0.05)
        self._state_error = f"{type(last).__name__}: {last}"
        raise OSError(self._state_error)

    # ---------- 任务库（持久化队列） ----------
    def task_queue_snapshot(self, limit: int = 200,
                            status: Optional[str] = None,
                            kind: Optional[str] = None) -> Dict[str, Any]:
        cfg = dict(self.profile.task_queue or {})
        counts = {s: 0 for s in ("queued", "running", "succeeded", "failed",
                                 "canceled")}
        counts.update({"unfinished": 0, "total": 0})
        tasks: List[Dict[str, Any]] = []
        last_nightly: Dict[str, Any] = {}
        error = self._queue_error or self._queue_recover_error
        if self.queue is not None:
            try:
                counts = self.queue.counts()
                tasks = self.queue.list_tasks(status=status, limit=limit,
                                              kind=kind)
                # 列表接口不返回整段 inline base64：每 15 秒轮询 200/2000 条任务时
                # 附件会把响应撑爆；详情单独走 queue_task_detail 按需取。
                tasks = [self._task_public_summary(t) for t in tasks]
                try:
                    last_nightly = json.loads(
                        self.queue.get_meta("last_nightly_summary") or "{}")
                except ValueError:
                    last_nightly = {}
            except Exception as e:  # noqa: BLE001
                error = error or f"任务库读取失败：{type(e).__name__}: {e}"
        worker_error = self._queue_worker.error if self._queue_worker else ""
        return {
            "enabled": self.queue is not None,
            "configured": bool(self._queue_enabled),
            "backend": str(cfg.get("backend") or ""),
            "concurrency": int(cfg.get("concurrency") or 0),
            "nightly": str(cfg.get("nightly") or ""),
            "max_attempts": int(cfg.get("max_attempts") or 0),
            "retention_days": int(cfg.get("retention_days") or 0),
            "path": self.queue.sqlite_path if self.queue is not None else "",
            "worker": bool(self._queue_worker and self._queue_worker.alive),
            "error": error or worker_error,
            "counts": counts,
            "tasks": tasks,
            "last_nightly": last_nightly,
            "config": {k: v for k, v in cfg.items() if k != "password"},
        }

    @staticmethod
    def _task_public_summary(task: Dict[str, Any]) -> Dict[str, Any]:
        """复制一条任务用于列表展示：剥掉内联 base64/data 附件，保留元信息。"""
        out = copy.deepcopy(task or {})
        out["created_iso"] = _iso(out.get("created_at"))
        out["updated_iso"] = _iso(out.get("updated_at"))
        out["started_iso"] = _iso(out.get("started_at"))
        out["finished_iso"] = _iso(out.get("finished_at"))

        def scrub(obj: Any, depth: int = 0) -> Any:
            if depth > 12:
                return obj
            if isinstance(obj, dict):
                for k in list(obj.keys()):
                    v = obj[k]
                    if k in ("base64", "data"):
                        size = len(v) if isinstance(v, str) else 0
                        obj[k] = ""
                        obj["omitted_attachment"] = True
                        obj["attachment_size"] = size
                        continue
                    if k == "value" and isinstance(v, str) and v.startswith("data:"):
                        obj[k] = ""
                        obj["omitted_attachment"] = True
                        obj["attachment_size"] = len(v)
                        continue
                    obj[k] = scrub(v, depth + 1)
                return obj
            if isinstance(obj, list):
                return [scrub(x, depth + 1) for x in obj]
            if isinstance(obj, str) and (obj.startswith("data:") or len(obj) > 4096) \
                    and ("base64" in obj[:64] or obj.startswith("data:")):
                return "[omitted:%d]" % len(obj)
            return obj

        out["params"] = scrub(out.get("params"))
        if "result" in out:
            out["result"] = scrub(out.get("result"))
        return out

    def queue_task_detail(self, task_id: str) -> Dict[str, Any]:
        """单条任务详情（含内联附件），页面认领后按需获取。"""
        if self.queue is None:
            return {"ok": False, "code": "queue_error",
                    "error": self._queue_error or "任务库不可用"}
        task = self.queue.get(str(task_id or ""))
        if task is None:
            return {"ok": False, "code": "task_missing",
                    "error": f"任务库里没有 {task_id!r}"}
        task = copy.deepcopy(task)
        task["created_iso"] = _iso(task.get("created_at"))
        task["updated_iso"] = _iso(task.get("updated_at"))
        task["started_iso"] = _iso(task.get("started_at"))
        task["finished_iso"] = _iso(task.get("finished_at"))
        return {"ok": True, "task": task}

    @staticmethod
    def _normalize_ui_spec(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """把一条 UI 任务规整成 ``{windows, next, ...}``；不合法返回 None。"""
        payload = payload if isinstance(payload, dict) else {}
        raw = payload.get("params") if isinstance(payload.get("params"), dict) else payload
        spec: Dict[str, Any] = {}
        windows = raw.get("windows")
        fields = raw.get("fields")
        if isinstance(windows, dict):
            norm: Dict[str, Any] = {}
            for wid, val in windows.items():
                wid = str(wid or "").strip()
                if not wid:
                    continue
                if isinstance(val, dict):
                    typ = str(val.get("type") or val.get("kind") or "auto").lower()
                    if typ not in ("auto", "text", "textarea", "number", "password",
                                   "search", "select", "checkbox", "radio", "file",
                                   "image"):
                        return None
                    if typ in ("file", "image"):
                        if not (val.get("path") or val.get("paths")
                                or val.get("base64") or val.get("data")):
                            return None
                    norm[wid] = dict(val)
                else:
                    norm[wid] = {"type": "text", "value": "" if val is None else str(val)}
            spec["windows"] = norm
        elif isinstance(fields, list):
            norm = {}
            for item in fields:
                if not isinstance(item, dict):
                    continue
                wid = str(item.get("id") or "").strip()
                if not wid:
                    continue
                norm[wid] = {k: v for k, v in item.items() if k != "id"}
            if not norm:
                return None
            spec["windows"] = norm
        else:
            return None
        if not spec.get("windows"):
            return None
        for key in ("page", "url", "app", "timeout", "capture", "wait"):
            if key in raw:
                spec[key] = raw[key]
        nxt = raw.get("next")
        if isinstance(nxt, str):
            nxt = {"action": "click", "id": nxt}
        if isinstance(nxt, dict):
            action = str(nxt.get("action") or ("click" if nxt.get("id") else "none")).lower()
            if action not in ("click", "none"):
                return None
            if action == "click" and not nxt.get("id"):
                return None
            spec["next"] = dict(nxt, action=action)
        if "timeout" in spec:
            try:
                spec["timeout"] = float(spec["timeout"])
            except (TypeError, ValueError):
                return None
        if "wait" in spec and not isinstance(spec["wait"], dict):
            return None
        if "capture" in spec and not isinstance(spec["capture"], dict):
            return None
        return spec

    # ---------- UI 任务：附件读取与 wait 条件 ----------
    def ui_wait_js_allowed(self) -> bool:
        """页面端 ``wait.js`` 是否允许执行；默认关（issue #207）。"""
        cfg = dict(self.profile.task_queue or {})
        return bool(cfg.get("allow_wait_js", False))

    def ui_upload_dir(self) -> Path:
        """UI 任务附件的默认目录：和配置/状态目录分开，避免把凭据一起放进来。"""
        cfg = dict(self.profile.task_queue or {})
        raw = cfg.get("ui_upload_dir")
        if raw:
            p = Path(str(raw)).expanduser()
            if not p.is_absolute():
                p = Path(self.profile_path).expanduser().resolve().parent / p
            return p.resolve()
        state_dir = Path(str(self.state_path)).expanduser().resolve().parent
        # 同一配置目录下多个 profile 各用各的目录，避免附件互相可见/串用。
        return (state_dir / (Path(str(self.state_path)).stem + ".panel_uploads")).resolve()

    def _ui_upload_roots(self) -> List[Path]:
        """UI 任务附件允许读取的根目录。

        默认只允许 ``ui_upload_dir()``（默认 state 目录下的 ``.panel_uploads``）；
        profile 里写 ``task_queue.ui_upload_roots`` 时按它来（相对路径按 profile
        目录解析），显式给了就只认这几条；空列表表示禁止读取任何附件。
        """
        prof_dir = Path(self.profile_path).expanduser().resolve().parent
        cfg = dict(self.profile.task_queue or {})
        raw = cfg.get("ui_upload_roots")
        if isinstance(raw, (list, tuple)):
            roots: List[Path] = []
            for item in raw:
                p = Path(str(item)).expanduser()
                if not p.is_absolute():
                    p = prof_dir / p
                resolved = p.resolve()
                if resolved not in roots:
                    roots.append(resolved)
            return roots
        return [self.ui_upload_dir()]

    def _ui_wait_js_allowed_for(self, spec: Dict[str, Any]) -> bool:
        """这条任务是否允许带 ``wait.js``：默认只有 profile 显式开启才放行。"""
        if self.ui_wait_js_allowed():
            return True
        waits: List[Dict[str, Any]] = []
        if isinstance(spec.get("wait"), dict):
            waits.append(spec["wait"])
        nxt = spec.get("next")
        if isinstance(nxt, dict) and isinstance(nxt.get("wait"), dict):
            waits.append(nxt["wait"])
        return not any(str(w.get("js") or "").strip() for w in waits)

    def _inline_ui_files(self, spec: Dict[str, Any],
                         limit: int = 8 * 1024 * 1024,
                         roots: Optional[Sequence[Path]] = None) -> None:
        """图片/文件在入库时就读成 base64 塞进任务 JSON，页面端不再依赖服务端路径。

        读取只允许落在 ``_ui_upload_roots()`` 之内（``path`` / ``paths`` / ``value``
        三条来源走同一个校验），越界直接报错——面板不能变成任意文件读取入口。
        """
        used = 0
        allowed = [Path(r).expanduser().resolve()
                   for r in (roots if roots is not None else self._ui_upload_roots())]

        def _read(path: Any) -> Tuple[str, str]:
            nonlocal used
            p = Path(str(path)).expanduser()
            try:
                target = p.resolve(strict=True)
            except (OSError, RuntimeError):
                raise ValueError(f"文件不存在或不可访问：{p}") from None
            if not any(target == r or r in target.parents for r in allowed):
                raise ValueError(
                    f"路径不在允许读取的范围内：{p}"
                    f"（可读根：{'、'.join(str(r) for r in allowed)}）")
            blob = target.read_bytes()
            used += len(blob)
            if used > limit:
                raise ValueError(f"UI 任务附件超过 {limit // 1024 // 1024}MB 上限")
            return target.name, base64.b64encode(blob).decode("ascii")

        for wid, val in list((spec.get("windows") or {}).items()):
            if not isinstance(val, dict):
                continue
            typ = str(val.get("type") or val.get("kind") or "auto").lower()
            if typ not in ("file", "image") and not any(
                    k in val for k in ("path", "paths", "base64", "data", "files")):
                continue
            files: List[Dict[str, Any]] = []
            raw_files = val.get("files")
            if isinstance(raw_files, list):
                for item in raw_files:
                    if not isinstance(item, dict):
                        continue
                    if item.get("path"):
                        name, b64 = _read(item["path"])
                        files.append({"name": str(item.get("name") or name),
                                      "base64": b64})
                    elif item.get("base64") or item.get("data"):
                        files.append({"name": str(item.get("name") or "file"),
                                      "base64": item.get("base64") or item.get("data")})
                    elif item.get("value"):
                        raw = str(item["value"])
                        if raw.startswith("data:"):
                            files.append({"name": str(item.get("name") or "file"),
                                          "base64": raw})
                        else:
                            name, b64 = _read(raw)
                            files.append({"name": str(item.get("name") or name),
                                          "base64": b64})
            if val.get("paths") and isinstance(val["paths"], list):
                for p in val["paths"]:
                    name, b64 = _read(p)
                    files.append({"name": name, "base64": b64})
            if val.get("path"):
                name, b64 = _read(val["path"])
                files.append({"name": str(val.get("name") or name), "base64": b64})
            if val.get("base64") or val.get("data"):
                files.append({"name": str(val.get("name") or "file"),
                              "base64": val.get("base64") or val.get("data")})
            if val.get("value") and not files:
                raw = str(val["value"])
                if raw.startswith("data:"):
                    files.append({"name": str(val.get("name") or "file"),
                                  "base64": raw})
                else:
                    name, b64 = _read(raw)
                    files.append({"name": str(val.get("name") or name),
                                  "base64": b64})
            if not files:
                raise ValueError(f"窗口 {wid!r} 没有可写入的图片/文件数据")
            clean = {"type": "image" if typ == "image" else "file",
                     "files": files}
            spec["windows"][wid] = clean

    def enqueue_ui_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把一条「按 DOM id 填输入窗口 + 下一步」任务放进任务库。"""
        if self.queue is None:
            return {"ok": False, "code": "queue_error",
                    "error": self._queue_error or "任务库不可用"}
        payload = payload if isinstance(payload, dict) else {}
        spec = self._normalize_ui_spec(payload)
        if spec is not None and not self._ui_wait_js_allowed_for(spec):
            return {"ok": False, "code": "bad_request",
                    "error": ("wait.js 已禁用：请改用 wait.selector / text / visible / "
                              "attr 等声明式条件，或在 profile 的 "
                              "task_queue.allow_wait_js 显式开启")}
        if spec is None:
            return {"ok": False, "code": "bad_request",
                    "error": ("UI 任务需要 windows（{窗口 id: 文本或 {type,value/path/base64}}）"
                              "与合法的 next；窗口 id 必须是页面 DOM 元素 id")}
        try:
            self._inline_ui_files(spec)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "code": "bad_request",
                    "error": f"UI 任务附件读取失败：{e}"}
        try:
            task, created = self.queue.enqueue(
                capability="ui", action="fill", kind="ui", params=spec,
                source=str(payload.get("source") or "panel-ui"),
                idempotency_key=str(payload.get("idempotency_key") or ""),
                max_attempts=payload.get("max_attempts"))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "code": "queue_error",
                    "error": f"UI 任务入库失败：{type(e).__name__}: {e}"}
        self.wake_queue()
        return {"ok": True, "task": task, "queued": True,
                "idempotent": not created}

    def enqueue_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把一条活放进任务库；不要求当前有空闲 Agent，排队等 worker 提交。"""
        if isinstance(payload, dict):
            kind = str(payload.get("kind") or "").lower()
            ui_like = bool(payload.get("windows") or payload.get("fields")) or (
                isinstance(payload.get("params"), dict)
                and bool(payload["params"].get("windows") or payload["params"].get("fields")))
            if kind == "ui" or (ui_like and not payload.get("role")
                                and not payload.get("capability")):
                return self.enqueue_ui_task(payload)
        if self.queue is None:
            return {"ok": False, "code": "queue_error",
                    "error": self._queue_error or "任务库不可用"}
        payload = payload if isinstance(payload, dict) else {}
        role_name = str(payload.get("role") or payload.get("capability")
                        or "").strip()
        action = str(payload.get("action") or "").strip()
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"ok": False, "code": "bad_request",
                    "error": "params 应为 JSON 对象"}
        agent_id = str(payload.get("agent") or payload.get("agent_id")
                       or "").strip()
        model_kind = str(payload.get("model_kind") or "").strip().lower()
        idempotency_key = str(payload.get("idempotency_key") or "").strip()
        source = str(payload.get("source") or "panel")
        max_attempts = payload.get("max_attempts")
        live_only = False
        role = self.profile.roles.get(role_name)
        if role is None:
            # 和 _dispatch_live_only 保持同一套校验：公司/园区前缀、model_kind、
            # 在线席位必须真的支持该角色/动作，并按模型类型筛席位。
            if str(getattr(self.profile, "kind", "") or "") in ("company", "park"):
                own_prefix = str(self.profile.name) + "/"
                if not role_name.startswith(own_prefix):
                    return {"ok": False, "code": "role_missing",
                            "error": (f"角色 {role_name!r} 不属于当前公司/部门 "
                                      f"{self.profile.name!r}（需要 {own_prefix} 前缀）")}
            if model_kind and model_kind not in ("judge", "think"):
                return {"ok": False, "code": "bad_request",
                        "error": "model_kind 只能是 judge / think"}
            live = self.hub.agents() if self.hub.configured else None
            if live is None:
                return {"ok": False, "code": "role_missing",
                        "error": (f"profile 未登记角色 {role_name!r}，且 Hub 不可用/离线；"
                                  "先接通 Hub 或把角色写进 profile")}
            alive = [a for a in live if a.get("alive")]
            role_agents: List[Dict[str, Any]] = []
            live_actions: List[str] = []
            for a in alive:
                for r in a.get("roles") or []:
                    if str(r.get("name") or "") != role_name:
                        continue
                    role_agents.append(a)
                    for act in r.get("actions") or []:
                        if str(act) not in live_actions:
                            live_actions.append(str(act))
            if not role_name or not role_agents:
                return {"ok": False, "code": "role_missing",
                        "error": (f"没有这个角色：{role_name!r}"
                                  "（profile 未登记，Hub 上也没有在线席位）")}
            if not action:
                action = live_actions[0] if live_actions else ""
            if action not in live_actions:
                return {"ok": False, "code": "action_missing",
                        "error": (f"角色 {role_name!r} 不支持动作 {action!r}"
                                  f"（在线可选：{live_actions}）")}
            supports = []
            for a in role_agents:
                ok = any(str(r.get("name") or "") == role_name
                         and action in (r.get("actions") or [])
                         for r in (a.get("roles") or []))
                if ok:
                    supports.append(a)
            if model_kind:
                supports = [a for a in supports
                            if str(a.get("model_kind") or "").strip().lower() == model_kind]
                if not supports:
                    return {"ok": False, "code": "model_kind_mismatch",
                            "error": (f"任务要求 {model_kind} 模型，但在线席位里没有"
                                      f"同时支持 {role_name}/{action} 的 {model_kind} Agent")}
            target = ""
            if agent_id:
                target = str(agent_id)
                if not any(str(a.get("agent_id") or "") == target for a in supports):
                    return {"ok": False, "code": "agent_missing",
                            "error": (f"在线 Agent {target!r} 不支持 {role_name}/{action}"
                                      + (f" 且模型类型为 {model_kind}" if model_kind else ""))}
            elif model_kind:
                best = sorted(supports, key=lambda a: (
                    1 if int(a.get("available_slots") or 0) <= 0 else 0,
                    -int(a.get("available_slots") or 0),
                    int(a.get("in_use") or 0),
                    str(a.get("agent_id") or "")))
                target = str(best[0].get("agent_id") or "") if best else ""
            chosen = next((a for a in supports
                           if not target or str(a.get("agent_id") or "") == target), {})
            agent_id = target or agent_id
            live_only = True
            model_info = {"key": "",
                          "kind": str(chosen.get("model_kind") or model_kind or ""),
                          "model": str(chosen.get("model") or "")}
        else:
            if not action:
                action = role.actions[0] if role.actions else ""
            if action not in role.actions:
                return {"ok": False, "code": "action_missing",
                        "error": (f"角色 {role_name!r} 不支持动作 {action!r}"
                                  f"（可选：{role.actions}）")}
            deployable = self.profile.deployable(role)
            if not deployable["ok"]:
                return {"ok": False, "code": deployable["code"],
                        "error": f"不可入库：{deployable['reason']}"}
            if model_kind:
                if model_kind not in ("judge", "think"):
                    return {"ok": False, "code": "bad_request",
                            "error": "model_kind 只能是 judge / think"}
                actual = str((deployable.get("model") or {}).get("kind") or "")
                if actual != model_kind:
                    return {"ok": False, "code": "model_kind_mismatch",
                            "error": (f"任务要求 {model_kind} 模型，但角色 "
                                      f"{role_name!r} 绑的是 {actual or '未配置'} 模型")}
            if agent_id and agent_id not in self.profile.agents:
                return {"ok": False, "code": "agent_missing",
                        "error": f"没有这个 Agent：{agent_id!r}"}
            if agent_id and role.agent and agent_id != role.agent:
                return {"ok": False, "code": "not_in_agent",
                        "error": (f"角色 {role_name!r} 不属于 Agent {agent_id!r}")}
            model_info = deployable.get("model") or {}
        try:
            task, created = self.queue.enqueue(
                capability=role_name, action=action, params=params,
                agent_id=agent_id, model_kind=model_kind, source=source,
                idempotency_key=idempotency_key, max_attempts=max_attempts)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "code": "queue_error",
                    "error": f"任务入库失败：{type(e).__name__}: {e}"}
        if isinstance(task, dict):
            task = dict(task)
            task["model"] = model_info
            task["live_only"] = live_only
        self.wake_queue()
        return {"ok": True, "task": task, "queued": True,
                "idempotent": not created}

    def wake_queue(self) -> None:
        worker = self._queue_worker
        if worker is not None:
            worker.wake()

    def start_queue_worker(self) -> None:
        if self.queue is None:
            return
        if self._queue_worker is not None and self._queue_worker.alive:
            return
        if not self._queue_ui_recovered:
            # 只在进程首次启动时恢复上次没跑完的 UI 任务；后续 reload / 重启
            # worker 不能把其它页面正在执行中的任务误判为中断。
            self._queue_ui_recovered = True
            try:
                self._queue_recover_ui(self.queue, time.time())
                self._queue_recover_error = ""
            except Exception as e:  # noqa: BLE001 - 记录错误并通过快照上报
                self._queue_recover_error = (
                    f"UI 任务恢复失败：{type(e).__name__}: {e}")
        interval = float((self.profile.task_queue or {}).get("poll_interval") or 2.0)
        self._queue_generation += 1
        gen = self._queue_generation
        worker = QueueWorker(
            lambda: self._queue_tick(gen), interval=interval,
            name=f"panel-task-queue-{self.profile.name}")
        self._queue_worker = worker
        worker.start()

    def stop_queue_worker(self, timeout: float = 5.0) -> bool:
        self._queue_generation += 1
        worker = self._queue_worker
        if worker is None:
            return True
        stopped = worker.stop(timeout=timeout)
        if stopped or not worker.alive:
            if self._queue_worker is worker:
                self._queue_worker = None
        return stopped

    def tick_queue(self) -> None:
        """跑一轮：对账 running → 夜间巡检 → 按并发补提交 queued。"""
        self._queue_tick()

    def _queue_recover_ui(self, q: TaskQueue, now: float) -> None:
        """服务重启后，上一次没跑完的 UI 任务不能永远卡在 running。"""
        for t in q.iter_tasks(status="running", order="asc"):
            if str(t.get("kind") or "dispatch") != "ui":
                continue
            if int(t.get("attempts") or 0) < int(t.get("max_attempts") or 1):
                q.requeue(t["id"], error="服务重启：UI 执行中断，重新排队",
                          next_run_at=now, expected_status="running")
            else:
                q.finish(t["id"], "failed",
                         error="服务重启：UI 执行中断且已达最大重试次数",
                         expected_status="running")

    def _queue_tick(self, generation: Optional[int] = None) -> None:
        if generation is not None and generation != self._queue_generation:
            return
        # tick 互斥：reload 期间旧 worker 还在跑 Hub I/O 时，新 worker 不能并发
        # 认领/提交同一批任务造成超并发或覆盖队列认领。
        if not self._queue_lock.acquire(blocking=False):
            return
        try:
            if generation is not None and generation != self._queue_generation:
                return
            q = self.queue
            if q is None:
                return
            now = time.time()
            self._queue_reconcile(q, now)
            self._queue_nightly(q, now)
            self._queue_dispatch(q, now)
        finally:
            self._queue_lock.release()

    def _queue_reconcile(self, q: TaskQueue, now: float) -> None:
        if not self.hub.configured:
            return
        for t in q.iter_tasks(status="running", order="asc"):
            if str(t.get("kind") or "dispatch") == "ui":
                continue
            hub_id = str(t.get("hub_task_id") or "")
            if not hub_id:
                q.requeue(t["id"],
                          error="任务库记录缺少 Hub 任务号，重新排队",
                          next_run_at=now, expected_status="running")
                continue
            remote = self.hub.task(hub_id)
            if not remote:
                continue
            state = str(remote.get("state") or "")
            if state in ("succeeded", "failed", "canceled", "cancelled",
                         "timeout", "expired"):
                self._queue_finish_from_hub(q, t["id"], remote,
                                            expected_status="running")

    def _queue_nightly(self, q: TaskQueue, now: float,
                       force: bool = False) -> Optional[Dict[str, Any]]:
        nightly = str(q.cfg.get("nightly") or "")
        local = datetime.now()
        today = local.strftime("%Y-%m-%d")
        if not force:
            if not nightly:
                return None
            try:
                hh, mm = [int(x) for x in nightly.split(":")]
            except (ValueError, AttributeError):
                return None
            if (local.hour, local.minute) < (hh, mm):
                return None
            if q.get_meta("last_nightly_date") == today:
                return None
        stale_timeout = float(q.cfg.get("stale_timeout") or 3600.0)
        requeued = stale = gave_up = 0
        for t in q.iter_tasks(status="running", order="asc"):
            kind = str(t.get("kind") or "dispatch")
            hub_id = str(t.get("hub_task_id") or "")
            remote = (self.hub.task(hub_id)
                      if kind != "ui" and self.hub.configured and hub_id else None)
            if remote:
                rstate = str(remote.get("state") or "")
                if rstate in ("succeeded", "failed", "canceled", "cancelled",
                              "timeout", "expired"):
                    # Hub 上已经终态：先对账落终态，不能当成本地卡住再重排。
                    self._queue_finish_from_hub(q, t["id"], remote,
                                                expected_status="running")
                    continue
                if remote is not None:
                    # Hub 上还有记录（即使 state 暂时为空）说明未确认终态，
                    # 不是本地卡住，不能因为本地计时长就重排。
                    continue
            if kind == "ui":
                lease_until = t.get("lease_expires_at")
                if lease_until is None:
                    started = float(t.get("started_at") or t.get("updated_at") or 0)
                    if now - started <= stale_timeout:
                        continue
                elif float(lease_until) > now:
                    continue
            else:
                started = float(t.get("started_at") or t.get("updated_at") or 0)
                if now - started <= stale_timeout:
                    continue
            stale += 1
            if int(t.get("attempts") or 0) < int(t.get("max_attempts") or 1):
                done = q.requeue(
                    t["id"], error="夜间巡检：执行超时，重新排队",
                    next_run_at=now, expected_status="running",
                    lease_expired_before=now if kind == "ui" else None)
                if done is not None:
                    requeued += 1
            else:
                done = q.finish(
                    t["id"], "failed",
                    error="夜间巡检：执行超时且已达最大重试次数",
                    expected_status="running",
                    lease_expired_before=now if kind == "ui" else None)
                if done is not None:
                    gave_up += 1
        for t in q.iter_tasks(status="failed", order="asc"):
            if int(t.get("attempts") or 0) < int(t.get("max_attempts") or 1):
                prev = str(t.get("error") or "")
                # 已确认 Hub 终态的失败任务必须换新幂等键，否则重试只会拿回旧失败。
                done = q.requeue(
                    t["id"], error=(prev + " | 夜间巡检重试").strip(" |"),
                    next_run_at=now, expected_status="failed",
                    rotate_hub_key=bool(t.get("hub_task_id")))
                if done is not None:
                    requeued += 1
        retention_days = int(q.cfg.get("retention_days") or 0)
        purged = q.purge_history(now, retention_days) if retention_days > 0 else 0
        summary = {"date": today, "at": now, "stale": stale,
                   "requeued": requeued, "gave_up": gave_up,
                   "purged": purged, "retention_days": retention_days,
                   "unfinished": q.counts().get("unfinished", 0)}
        q.set_meta("last_nightly_summary",
                   json.dumps(summary, ensure_ascii=False))
        if not force:
            q.set_meta("last_nightly_date", today)
        return summary

    def run_queue_sweep(self) -> Dict[str, Any]:
        if self.queue is None:
            return {"ok": False, "code": "queue_error", "error": self._queue_error or "任务库不可用"}
        try:
            now = time.time()
            self._queue_reconcile(self.queue, now)
            summary = self._queue_nightly(self.queue, now, force=True)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "code": "queue_error",
                    "error": f"任务库巡检失败：{type(e).__name__}: {e}"}
        self.wake_queue()
        return {"ok": True, "summary": summary,
                "counts": self.queue.counts()}

    def _queue_supports(self, task: Dict[str, Any],
                        alive: Sequence[Dict[str, Any]]) -> bool:
        cap = str(task.get("capability") or "")
        action = str(task.get("action") or "")
        if str(getattr(self.profile, "kind", "") or "") in ("company", "park"):
            if not cap.startswith(str(self.profile.name) + "/"):
                return False
        model_kind = str(task.get("model_kind") or "").strip().lower()
        for a in alive:
            if model_kind and str(a.get("model_kind") or "").strip().lower() != model_kind:
                continue
            for r in a.get("roles") or []:
                if (str(r.get("name") or "") == cap
                        and action in (r.get("actions") or [])):
                    return True
        return False

    def _queue_dispatch(self, q: TaskQueue, now: float) -> None:
        cfg = self.profile.task_queue or {}
        try:
            running = q.count_tasks(status="running", exclude_kind="ui")
        except Exception:  # noqa: BLE001
            return
        slots = int(cfg.get("concurrency") or 10) - running
        if slots <= 0:
            return
        live = self.hub.agents() if self.hub.configured else None
        alive = [a for a in (live or []) if a.get("alive")]
        # 只取 dispatch 任务（SQL 里排除 ui），并游标分页，UI 队列再长也不会
        # 把真正要派发的任务挤到 1000 条窗口之外。
        for t in q.iter_tasks(status="queued", order="asc",
                              exclude_kind="ui"):
            if slots <= 0:
                break
            nxt = t.get("next_run_at")
            if nxt is not None and float(nxt) > now:
                continue
            if not self.hub.configured or live is None or not alive:
                continue
            if not self._queue_supports(t, alive):
                continue
            claimed = q.claim(t["id"], owner=self._queue_owner,
                              lease_seconds=float(cfg.get("stale_timeout") or 3600.0))
            if claimed is None:
                continue
            slots -= 1
            try:
                self._queue_submit(q, claimed, alive)
            except Exception as e:  # noqa: BLE001
                self._queue_submit_failed(q, claimed, e, now)

    def _queue_submit(self, q: TaskQueue, task: Dict[str, Any],
                      alive: Sequence[Dict[str, Any]]) -> None:
        cap = str(task.get("capability") or "")
        action = str(task.get("action") or "")
        if str(getattr(self.profile, "kind", "") or "") in ("company", "park"):
            own_prefix = str(self.profile.name) + "/"
            if not cap.startswith(own_prefix):
                raise ValueError(
                    f"角色 {cap!r} 不属于当前公司/部门 {self.profile.name!r}")
        requested = str(task.get("agent_id") or "")
        model_kind = str(task.get("model_kind") or "").strip().lower()
        supports: List[Dict[str, Any]] = []
        for a in alive:
            if model_kind and str(a.get("model_kind") or "").strip().lower() != model_kind:
                continue
            if any(str(r.get("name") or "") == cap
                   and action in (r.get("actions") or [])
                   for r in (a.get("roles") or [])):
                supports.append(a)
        if not supports:
            raise ValueError(
                f"没有在线席位支持 {cap}/{action}"
                + (f" 且模型类型为 {model_kind}" if model_kind else ""))
        live_ids = {str(a.get("agent_id") or "") for a in supports}
        if requested and requested not in live_ids:
            raise ValueError(f"在线 Agent {requested!r} 不支持 {cap}/{action}")
        target = requested
        if not target and model_kind:
            best = sorted(supports, key=lambda a: (
                1 if int(a.get("available_slots") or 0) <= 0 else 0,
                -int(a.get("available_slots") or 0),
                int(a.get("in_use") or 0),
                str(a.get("agent_id") or "")))
            target = str(best[0].get("agent_id") or "") if best else ""
        params = dict(task.get("params") or {})
        round_id = str(task.get("round_id") or "") or (
            "round-" + uuid.uuid4().hex[:10])
        params["_round"] = round_id
        # 服务端强制归属，忽略客户端自带的 _app。
        params["_app"] = self.profile.name
        idem = str(task.get("hub_idem_key") or "").strip()
        if not idem:
            idem = "queue-" + str(task.get("id") or "") + "-" + uuid.uuid4().hex[:8]
            saved = q.update_if(task["id"], expected_status="running",
                                expected_owner=self._queue_owner,
                                hub_idem_key=idem, updated_at=time.time())
            if saved is None:
                raise ValueError("任务认领已失效，不能提交 Hub")
            task["hub_idem_key"] = idem
        timeout_s = float((self.profile.task_queue or {}).get("task_timeout")
                          or ORCH_TASK_TIMEOUT_S)
        res = self._hub_submit(cap, action, params, target, idem,
                               timeout_s=timeout_s)
        body = (res.get("task") if isinstance(res, dict)
                and isinstance(res.get("task"), dict) else res) or {}
        hub_id = str(body.get("id") or (res or {}).get("id") or "")
        state = str(body.get("state") or (res or {}).get("state") or "")
        now = time.time()
        q.update_if(task["id"], expected_status="running",
                    expected_owner=self._queue_owner,
                    hub_task_id=hub_id, round_id=round_id,
                    agent_id=target if model_kind and target else task.get("agent_id") or "",
                    updated_at=now)
        if state in ("succeeded", "failed", "canceled", "cancelled",
                     "timeout", "expired"):
            self._queue_finish_from_hub(q, task["id"], body or res,
                                        expected_status="running")

    def _queue_submit_failed(self, q: TaskQueue, task: Dict[str, Any],
                             exc: Exception, now: float) -> None:
        msg = f"Hub 提交失败：{type(exc).__name__}: {exc}"
        attempts = int(task.get("attempts") or 0)
        max_attempts = int(task.get("max_attempts") or 1)
        if attempts >= max_attempts:
            q.finish(task["id"], "failed", error=msg,
                     expected_status="running")
        else:
            backoff = float((self.profile.task_queue or {}).get("retry_backoff")
                            or 30.0)
            # 不确定 Hub 是否收到请求：保留 hub_idem_key，重试沿用同一幂等键。
            q.requeue(task["id"], error=msg, next_run_at=now + max(0.0, backoff),
                      expected_status="running",
                      expected_owner=self._queue_owner)

    @staticmethod
    def _queue_finish_from_hub(q: TaskQueue, task_id: str,
                               remote: Dict[str, Any],
                               expected_status: Any = None) -> None:
        remote = remote if isinstance(remote, dict) else {}
        state = str(remote.get("state") or "")
        error = str(remote.get("error") or "")
        kwargs = {"expected_status": expected_status}
        if state == "succeeded":
            q.finish(task_id, "succeeded", result=remote.get("result"), **kwargs)
        elif state in ("canceled", "cancelled"):
            q.finish(task_id, "canceled", error=error or "Hub 已取消", **kwargs)
        else:
            q.finish(task_id, "failed",
                     error=error or f"Hub 任务 {state or '失败'}", **kwargs)

    def retry_queue_task(self, task_id: str) -> Dict[str, Any]:
        if self.queue is None:
            return {"ok": False, "code": "queue_error", "error": self._queue_error or "任务库不可用"}
        task = self.queue.get(task_id)
        if task is None:
            return {"ok": False, "code": "task_missing",
                    "error": f"任务库里没有 {task_id!r}"}
        if task.get("status") not in ("failed", "canceled"):
            return {"ok": False, "code": "bad_state",
                    "error": "只有失败 / 已取消的任务可以手动重新排队"}
        now = time.time()
        # 只有已确认 Hub 终态（有 hub_task_id）的失败任务才换新幂等键；
        # 网络不确定导致的失败保留旧 key，避免 Hub 重复执行同一任务。
        rotate = bool(task.get("hub_task_id")) or (
            task.get("status") == "canceled" and bool(task.get("hub_idem_key")))
        done = self.queue.requeue(
            task_id, error="手动重新排队", next_run_at=now,
            expected_status=["failed", "canceled"],
            rotate_hub_key=rotate, reset_attempts=True)
        if done is None:
            return {"ok": False, "code": "bad_state",
                    "error": "任务状态已变化，无法重新排队"}
        self.wake_queue()
        return {"ok": True, "task": self.queue.get(task_id)}

    def cancel_queue_task(self, task_id: str) -> Dict[str, Any]:
        if self.queue is None:
            return {"ok": False, "code": "queue_error", "error": self._queue_error or "任务库不可用"}
        task = self.queue.get(task_id)
        if task is None:
            return {"ok": False, "code": "task_missing",
                    "error": f"任务库里没有 {task_id!r}"}
        if task.get("status") != "queued":
            return {"ok": False, "code": "bad_state",
                    "error": "只有还在排队的任务可以从任务库取消"}
        done = self.queue.cancel(task_id, error="面板取消",
                                 expected_status="queued")
        if done is None:
            return {"ok": False, "code": "bad_state",
                    "error": "任务已被认领或状态已变化，无法取消"}
        return {"ok": True, "task": self.queue.get(task_id)}

    def claim_ui_queue_task(self, task_id: str, client: str = "") -> Dict[str, Any]:
        """页面轮询脚本认领一条 queued 的 UI 任务（原子置 running + 租约）。"""
        if self.queue is None:
            return {"ok": False, "code": "queue_error", "error": self._queue_error or "任务库不可用"}
        task = self.queue.get(task_id)
        if task is None:
            return {"ok": False, "code": "task_missing",
                    "error": f"任务库里没有 {task_id!r}"}
        if str(task.get("kind") or "dispatch") != "ui":
            return {"ok": False, "code": "bad_request",
                    "error": "这不是输入窗口任务"}
        if task.get("status") != "queued":
            return {"ok": False, "code": "bad_state",
                    "error": f"任务状态是 {task.get('status')!r}，不能认领"}
        lease_seconds = float((self.profile.task_queue or {}).get(
            "ui_lease_seconds") or 120.0)
        owner = str(client or "")
        claimed = self.queue.claim(task_id, owner=owner,
                                   lease_seconds=lease_seconds,
                                   agent_id=owner[:190] if owner else None)
        if claimed is None:
            return {"ok": False, "code": "bad_state",
                    "error": "任务已被别的页面认领"}
        return {"ok": True, "task": claimed}

    def heartbeat_ui_queue_task(self, task_id: str, client: str = "") -> Dict[str, Any]:
        """页面执行中续租，避免长任务被夜间巡检误判为卡住。"""
        if self.queue is None:
            return {"ok": False, "code": "queue_error", "error": self._queue_error or "任务库不可用"}
        lease_seconds = float((self.profile.task_queue or {}).get(
            "ui_lease_seconds") or 120.0)
        ok = self.queue.heartbeat(str(task_id), str(client or ""),
                                  lease_seconds=lease_seconds)
        if not ok:
            return {"ok": False, "code": "bad_state",
                    "error": "任务不在运行中或认领者不匹配"}
        return {"ok": True, "task": self.queue.get(str(task_id))}

    def complete_ui_queue_task(self, task_id: str, ok: bool,
                               result: Any = None, error: str = "",
                               client: str = "") -> Dict[str, Any]:
        """页面填完窗口并点了下一步后回报结果（带状态/认领者条件）。"""
        if self.queue is None:
            return {"ok": False, "code": "queue_error", "error": self._queue_error or "任务库不可用"}
        task = self.queue.get(task_id)
        if task is None:
            return {"ok": False, "code": "task_missing",
                    "error": f"任务库里没有 {task_id!r}"}
        if str(task.get("kind") or "dispatch") != "ui":
            return {"ok": False, "code": "bad_request",
                    "error": "这不是输入窗口任务"}
        if task.get("status") != "running":
            return {"ok": False, "code": "bad_state",
                    "error": f"任务状态是 {task.get('status')!r}，不能回报完成"}
        # 空 client 也作为 owner 条件：只能匹配空 owner，不能绕过已认领任务的租约。
        expected_owner = str(client or "")
        if ok:
            done = self.queue.finish(task_id, "succeeded", result=result,
                                     expected_status="running",
                                     expected_owner=expected_owner)
        else:
            done = self.queue.finish(task_id, "failed",
                                     error=str(error or "页面执行失败"),
                                     expected_status="running",
                                     expected_owner=expected_owner)
        if done is None:
            return {"ok": False, "code": "bad_state",
                    "error": "任务状态或认领者已变化，无法回报完成"}
        return {"ok": True, "task": done}

    # ---------- 读 ----------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            hub = self.hub.snapshot()
            busy = self._busy_by_role(hub)
            prof = self.profile
            activities = self._activity_rows(hub.get("tasks") or [])
            latest_root = ""
            owned_hub_tasks = self._owned_hub_tasks(hub.get("tasks") or [])
            for t in sorted(owned_hub_tasks,
                            key=lambda x: float(x.get("created") or 0), reverse=True):
                params = t.get("params") if isinstance(t.get("params"), dict) else {}
                if params.get("_round") and not params.get("_parent"):
                    latest_root = str(t.get("id") or "")
                    break
            task_ids = {str(t.get("id")) for t in owned_hub_tasks if t.get("id")}
            task_ids.update(str(t.get("hub_task")) for t in self._tasks
                            if t.get("hub_task"))
            cost = collect_cost(app_name=prof.name, roles=prof.roles.keys(),
                                task_ids=task_ids)
            agents = [self._agent_view(a, hub, busy) for a in prof.agents.values()]
            catalog = build_catalog(prof, hub.get("agents") or [])
            idle_agents = [{"id": a["id"], "title": a["title"],
                            "manager": a.get("manager") or "",
                            "roles": [r for r in a.get("roles") or []],
                            "model_kinds": a.get("model_kinds") or [],
                            "models": a.get("models") or [],
                            "slots": a.get("slots") or 0,
                            "in_use": a.get("in_use") or 0,
                            "available_slots": a.get("available_slots") or 0}
                           for a in agents if a.get("alive") and a.get("idle")]
            # profile 未登记的在线 Agent（attach 自定义 / 外部项目）也要出现在
            # 「空闲可接活」里；否则面板上看不见它，但编排目录里其实能派。
            profile_ids = {str(a.id) for a in prof.agents.values()}
            for a in hub.get("agents") or []:
                aid = str(a.get("agent_id") or "")
                if not aid or aid in profile_ids or not a.get("alive"):
                    continue
                if int(a.get("available_slots") or 0) <= 0:
                    continue
                model_names = list(a.get("models") or [])
                if a.get("model") and str(a["model"]) not in model_names:
                    model_names.insert(0, str(a["model"]))
                idle_agents.append({
                    "id": aid, "title": aid, "manager": "",
                    "roles": [str(r.get("name") or "") for r in (a.get("roles") or [])
                              if str(r.get("name") or "")],
                    "model_kinds": [str(a.get("model_kind"))]
                                   if a.get("model_kind") else [],
                    "models": [{"key": m, "kind": str(a.get("model_kind") or ""),
                                "model": m} for m in model_names],
                    "slots": int(a.get("slots") or 0),
                    "in_use": int(a.get("in_use") or 0),
                    "available_slots": int(a.get("available_slots") or 0),
                    "live_only": True,
                })
            live_agents = []
            for a in hub.get("agents") or []:
                aid = str(a.get("agent_id") or "")
                if not aid:
                    continue
                model_names = list(a.get("models") or [])
                if a.get("model") and str(a["model"]) not in model_names:
                    model_names.insert(0, str(a["model"]))
                prof_agent = prof.agents.get(aid)
                live_agents.append({
                    "id": aid,
                    "title": prof_agent.title if prof_agent is not None else aid,
                    "live_only": aid not in profile_ids,
                    "manager": prof_agent.manager if prof_agent is not None else "",
                    "roles": [str(r.get("name") or "") for r in (a.get("roles") or [])
                              if str(r.get("name") or "")],
                    "model": str(a.get("model") or ""),
                    "model_kind": str(a.get("model_kind") or ""),
                    "models": [{"key": m, "kind": str(a.get("model_kind") or ""),
                                "model": m} for m in model_names],
                    "slots": int(a.get("slots") or 0),
                    "in_use": int(a.get("in_use") or 0),
                    "available_slots": int(a.get("available_slots") or 0),
                    "alive": bool(a.get("alive")),
                })
            return {
                "profile": {"name": prof.name, "title": prof.title, "mode": prof.mode,
                            "kind": prof.kind, "description": prof.description,
                            "source": prof.source, "overlay": prof.overlay},
                "counts": prof.counts(),
                "hub": {"configured": hub["configured"], "online": hub["online"],
                        "offline": bool(hub.get("offline")),
                        "error": hub["error"],
                        "url": str(getattr(self.hub, "url", "") or ""),
                        "token_set": bool(getattr(self.hub, "token", "")),
                        "agents_alive": sum(1 for a in hub["agents"] if a.get("alive")),
                        "tasks_running": sum(1 for t in owned_hub_tasks
                                             if t.get("state") not in TERMINAL)},
                "agents": agents,
                "roles": [self._role_view(r, hub, busy, activities)
                          for r in prof.roles.values()],
                "skills": [s.as_dict() for s in prof.skills.values()],
                "knowledge": [k.as_dict() for k in prof.knowledge.values()],
                "models": [m.as_dict() for m in prof.models.values()],
                "tasks": self._tasks[-200:],
                "templates": [t.as_dict() for t in prof.tasks],
                "warnings": list(prof.warnings),
                "activity": activities[:200],
                "latest_round_task": latest_root,
                "idle_agents": idle_agents,
                "live_agents": live_agents,
                "catalog": catalog,
                "dispatchable_actions": dispatchable_catalog(catalog),
                "orchestrations": self._orchestration_views(cost),
                "registered_teams": list(self._registered_teams),
                "state": {"ok": not bool(self._state_error),
                          "error": self._state_error,
                          "path": str(self.state_path)},
                "cost": cost,
                "task_queue": self.task_queue_snapshot(),
                "security": {"wait_js_allowed": self.ui_wait_js_allowed(),
                             "ui_upload_dir": str(self.ui_upload_dir()),
                             "ui_upload_roots": [str(p) for p in self._ui_upload_roots()]},
            }

    def _orchestration_artifact_files(self, run: Dict[str, Any]) -> List[tuple[str, str, Path]]:
        files: List[tuple[str, str, Path]] = []
        seen = set()
        for nid, node in (run.get("nodes") or {}).items():
            for key, path in _walk_artifact_paths((node or {}).get("result")):
                marker = str(path)
                if marker in seen:
                    continue
                seen.add(marker)
                files.append((str(nid), key, path))
        return files

    def _orchestration_artifacts(self, run: Dict[str, Any]) -> List[Dict[str, Any]]:
        rid = str(run.get("id") or "")
        app = quote(self.profile.name)
        rows: List[Dict[str, Any]] = []
        output = str(run.get("output") or "")
        if output.strip():
            rows.append({"name": "report.md", "label": "下载报告",
                         "kind": "markdown", "size": len(output.encode()),
                         "href": f"/api/orchestration/{quote(rid)}/report?app={app}"})
        rows.append({"name": "execution-log.md", "label": "下载执行日志",
                     "kind": "markdown", "size": 0,
                     "href": f"/api/orchestration/{quote(rid)}/log?app={app}"})
        for index, (nid, key, path) in enumerate(
                self._orchestration_artifact_files(run)):
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            rows.append({"name": path.name, "label": f"下载 {path.name}",
                         "kind": path.suffix.lstrip(".") or "file",
                         "node": nid, "key": key, "size": size,
                         "href": (f"/api/orchestration/{quote(rid)}/artifact"
                                  f"?app={app}&index={index}")})
        return rows

    @staticmethod
    def _cost_text(cost: Optional[Dict[str, Any]]) -> str:
        if not cost:
            return "暂无"
        currency = str(cost.get("currency") or "CNY")
        symbol = "¥" if currency == "CNY" else currency + " "
        total = float(cost.get("total") or 0.0)
        calls = int(cost.get("calls") or 0)
        text = f"{symbol}{total:.4f}（{calls} 次调用）"
        if cost.get("missing"):
            text += " · 未定价：" + "、".join(str(x) for x in cost["missing"][:5])
        return text

    def _format_execution_log(self, run: Dict[str, Any],
                              round_cost: Optional[Dict[str, Any]] = None) -> str:
        nodes = run.get("nodes") or {}
        by_task = (round_cost or {}).get("by_task") or {}
        lines = [
            f"# 执行日志 · {run.get('id') or ''}",
            "",
            f"- 目标：{run.get('goal') or ''}",
            f"- 状态：{run.get('state') or ''}",
            f"- 轮次：{run.get('round') or ''}",
            f"- 规划来源：{run.get('plan_source') or ''}"
            + (f"（降级：{run.get('plan_reason')}）" if run.get("plan_degraded") else ""),
            f"- 创建：{_iso(run.get('created'))} · 更新：{_iso(run.get('updated'))}",
            f"- 本轮费用：{self._cost_text(round_cost)}",
        ]
        if run.get("error"):
            lines.append(f"- 错误：{run.get('error')}")
        lines += ["", "## 节点执行"]
        for nid, node in nodes.items():
            cost = by_task.get(str(node.get("task_id") or ""))
            lines.append(
                f"### {nid} · {node.get('capability') or ''}/{node.get('action') or ''}")
            lines.append(
                f"- 状态：{node.get('state') or ''} · Agent：{node.get('agent_id') or '-'}"
                f" · 任务：{node.get('task_id') or '-'}")
            lines.append(
                f"- 开始：{_iso(node.get('started'))} · 结束：{_iso(node.get('finished'))}")
            lines.append(f"- 费用：{self._cost_text(cost)}")
            params = {k: v for k, v in (node.get("params") or {}).items()
                      if not str(k).startswith("_")}
            if params:
                raw = json.dumps(params, ensure_ascii=False, default=str)
                lines.append("- 参数：" + raw[:600] + ("…" if len(raw) > 600 else ""))
            if node.get("summary"):
                lines.append("- 结果：" + str(node.get("summary"))[:600])
            if node.get("error"):
                lines.append("- 异常：" + str(node.get("error"))[:600])
            lines.append("")
        merge = run.get("merge") or {}
        lines += ["## 收口",
                  f"- 归并来源：{merge.get('source') or '-'}",
                  f"- 降级：{merge.get('degraded')}"]
        if merge.get("reason"):
            lines.append(f"- 原因：{merge.get('reason')}")
        if run.get("output"):
            lines += ["", "## 输出", str(run.get("output"))]
        return "\n".join(lines).strip() + "\n"

    def _orchestration_views(self,
                             global_cost: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        rounds = {str(r.get("round")): r for r in
                  ((global_cost or {}).get("rounds") or [])}
        views: List[Dict[str, Any]] = []
        for run in list(self._orchestrations.values())[-50:]:
            view = dict(run)
            view["artifacts"] = self._orchestration_artifacts(run)
            round_cost = rounds.get(str(run.get("round")))
            view["cost"] = round_cost
            view["execution_log"] = self._format_execution_log(run, round_cost)
            views.append(view)
        return views

    def get_orchestration(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self._orchestrations.get(str(run_id))
            return copy.deepcopy(run) if run else None

    def orchestration_log(self, run_id: str) -> Optional[str]:
        with self._lock:
            run = self._orchestrations.get(str(run_id))
            if run is None:
                return None
            run = copy.deepcopy(run)
        cost = collect_cost(app_name=self.profile.name,
                            roles=self.profile.roles.keys())
        round_cost = next((r for r in cost.get("rounds") or []
                           if str(r.get("round")) == str(run.get("round"))), None)
        return self._format_execution_log(run, round_cost)

    def data_interface(self) -> Dict[str, Any]:
        """启动/刷新时给页面看的本机数据接口状态。"""
        import urllib.request
        capability = f"{self.profile.name}/agent"
        live = self.hub.agents() if self.hub.configured else []
        hub_agents = [str(a.get("agent_id") or "") for a in (live or [])
                      if a.get("alive")
                      and any(str(r.get("name") or "") == capability
                              and "run" in (r.get("actions") or [])
                              for r in (a.get("roles") or []))]
        info: Dict[str, Any] = {}
        try:
            with urllib.request.urlopen(DSH_AGENT_BASE + "/akagent/status",
                                        timeout=3) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            info = {"_error": f"{type(e).__name__}: {e}"}
        datahub = str(info.get("datahub") or "")
        ak_data = str(info.get("ak_data") or "")
        dsh_ok = bool(hub_agents)
        items = [
            {"name": "DSH Agent / Hub", "ok": dsh_ok,
             "detail": (f"在线 Agent 支持 {capability}/run：{', '.join(hub_agents[:3])}"
                        if dsh_ok else
                        (f"没有在线 Agent 支持 {capability}/run"
                         + (f"；本机状态接口：{info.get('_error')}" if info.get('_error') else "")))},
            {"name": "DataHub", "ok": bool(datahub),
             "detail": datahub or (info.get("_error") or "未发现 datahub-multi-tier")},
            {"name": "AK Data", "ok": bool(ak_data),
             "detail": ak_data or (info.get("_error") or "未发现 ak-data")},
        ]
        return {"ok": bool(dsh_ok and datahub and ak_data),
                "dsh_agent": dsh_ok, "datahub": datahub, "ak_data": ak_data,
                "presets": list(info.get("presets") or []),
                "error": "" if (dsh_ok and datahub and ak_data) else "部分数据接口未接入",
                "items": items}

    def assign_agent(self, goal: str, preset: str = "", cwd: str = "",
                     images: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """把一句自然语言作为 Hub 任务发到本部门的 *agent/run 能力。"""
        goal = str(goal or "").strip()
        if not goal:
            return {"ok": False, "code": "bad_request", "error": "需要 goal"}
        capability = f"{self.profile.name}/agent"
        live = self.hub.agents() if self.hub.configured else []
        alive = [a for a in (live or []) if a.get("alive")
                 and any(str(r.get("name") or "") == capability
                         and "run" in (r.get("actions") or [])
                         for r in (a.get("roles") or []))]
        if not alive:
            return {"ok": False, "code": "agent_offline",
                    "error": (f"没有在线 Agent 支持 {capability}/run；"
                              "启动本部门 worker，或用远程 Agent 登记一个同名能力")}

        attachments: List[Dict[str, Any]] = []
        if isinstance(images, list) and images:
            upload_dir = (self.ui_upload_dir()
                          / ("up-" + uuid.uuid4().hex[:10]))
            try:
                upload_dir.mkdir(parents=True, exist_ok=True)
                for index, item in enumerate(images[:20]):
                    if not isinstance(item, dict):
                        continue
                    raw = str(item.get("data_base64") or "")
                    if not raw:
                        continue
                    if "," in raw:
                        raw = raw.split(",", 1)[1]
                    try:
                        blob = base64.b64decode(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    name = Path(str(item.get("name") or f"file-{index}")).name
                    if not name:
                        name = f"file-{index}"
                    path = upload_dir / f"{index}-{name}"
                    try:
                        path.write_bytes(blob)
                    except OSError:
                        continue
                    attachments.append({
                        "name": name, "type": str(item.get("type") or ""),
                        "path": str(path), "size": len(blob)})
            except OSError:
                attachments = []

        def planner(prompt: str, system: str) -> Dict[str, Any]:
            del prompt, system
            return {"ok": True, "text": json.dumps({
                "goal": goal,
                "nodes": [{
                    "id": "agent",
                    "capability": capability, "action": "run",
                    "params": {"goal": goal, "preset": str(preset or ""),
                               "cwd": str(cwd or ""),
                               "attachments": attachments},
                    "blocked_by": [],
                }],
            }, ensure_ascii=False)}

        res = self.orchestrate(goal, planner=planner, wait=False,
                               timeout_s=ORCH_TASK_TIMEOUT_S)
        rid = str((res.get("run") or {}).get("id") or "")
        if res.get("ok") and rid:
            with self._lock:
                run = self._orchestrations.get(rid)
                if run is not None:
                    run["plan_source"] = "dsh_agent"
                    run["mode"] = "agent"
                    try:
                        self._save_state()
                    except OSError:
                        pass
            res["mode"] = "agent"
            fresh = self.get_orchestration(rid)
            if fresh is not None:
                res["run"] = fresh
        return res

    def orchestration_artifact_path(self, run_id: str,
                                    index: Any) -> Optional[Path]:
        with self._lock:
            run = self._orchestrations.get(str(run_id))
            if run is None:
                return None
            try:
                idx = int(index)
            except (TypeError, ValueError):
                return None
            files = self._orchestration_artifact_files(run)
            if idx < 0 or idx >= len(files):
                return None
            return files[idx][2]

    def _task_owned_by_profile(self, task: Dict[str, Any]) -> bool:
        """Hub 任务是否属于当前面板/公司：优先 params._app，缺省按公司前缀兜底。"""
        params = task.get("params") if isinstance(task.get("params"), dict) else {}
        app = str(params.get("_app") or "").strip()
        cap = str(task.get("capability") or "")
        if app:
            return app == str(self.profile.name)
        if str(getattr(self.profile, "kind", "") or "") in ("company", "park"):
            return cap.startswith(str(self.profile.name) + "/")
        # 旧任务没有 _app：静态 app 面板沿用历史行为（保留测试/旧任务可见性）；
        # 公司/园区面板上面已按本公司 capability 前缀隔离。
        return True

    def _owned_hub_tasks(self, tasks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [t for t in tasks or [] if self._task_owned_by_profile(t)]

    def _busy_by_role(self, hub: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        busy: Dict[str, Dict[str, Any]] = {}
        for t in self._owned_hub_tasks(hub.get("tasks") or []):
            if t.get("state") in TERMINAL:
                continue
            cap = t.get("capability")
            if cap:
                busy.setdefault(cap, t)
        return busy

    def task_graph(self, task_id: str) -> Dict[str, Any]:
        """一条派活（轮次）的 DAG：节点是 Hub 任务，边是 `_parent`。

        面板派活带 `_round`；嵌套派活由 HubClient.submit 自动继承同一个 round
        和 `_parent`。这样不管执行器内部怎么拆，图上都能看到「谁调用了谁」。
        """
        target_id = str(task_id or "").strip()
        if not target_id:
            return {"ok": False, "code": "bad_request", "error": "缺少任务 id"}
        with self._lock:
            hub = self.hub.snapshot()
            # 只在本面板自己的任务范围内构图：不能看到/引用别家公司/应用的节点。
            tasks = self._owned_hub_tasks(hub.get("tasks") or [])
            by_id = {str(t.get("id")): t for t in tasks if t.get("id")}
            local = next((t for t in self._tasks
                          if str(t.get("id")) == target_id
                          or str(t.get("hub_task") or "") == target_id), None)
            if target_id not in by_id and local and local.get("hub_task"):
                target_id = str(local["hub_task"])
            target = by_id.get(target_id)
            if target is None:
                if local is None:
                    return {"ok": False, "code": "task_missing",
                            "error": f"没有这个任务：{task_id!r}"}
                return self._local_graph(local)

            def p(t: Dict[str, Any]) -> Dict[str, Any]:
                return t.get("params") if isinstance(t.get("params"), dict) else {}

            round_id = str(p(target).get("_round") or target_id)
            selected: Dict[str, Dict[str, Any]] = {
                tid: t for tid, t in by_id.items()
                if str(p(t).get("_round") or "") == round_id
            }
            selected[target_id] = target
            # 把祖先链补上（子任务可能只有 _parent 而没有 round）。
            queue = list(selected)
            while queue:
                cur = selected[queue.pop()]
                parent_id = str(p(cur).get("_parent") or "")
                if parent_id and parent_id in by_id and parent_id not in selected:
                    selected[parent_id] = by_id[parent_id]
                    queue.append(parent_id)
            # 再把同 round 内已选中节点的后代补上。
            changed = True
            while changed:
                changed = False
                for tid, t in by_id.items():
                    if tid in selected:
                        continue
                    if str(p(t).get("_parent") or "") in selected:
                        selected[tid] = t
                        changed = True

            nodes: List[Dict[str, Any]] = []
            edges: List[Dict[str, str]] = []
            for tid, t in selected.items():
                parent_id = str(p(t).get("_parent") or "")
                params = p(t)
                nodes.append({
                    "id": tid, "capability": t.get("capability") or "",
                    "action": t.get("action") or "",
                    "state": t.get("state") or "",
                    "agent_id": t.get("agent_id") or "",
                    "parent": parent_id,
                    "round": params.get("_round") or "",
                    "created_iso": _iso(t.get("created")),
                    "updated_iso": _iso(t.get("updated")),
                    "summary": _result_summary(t.get("result")),
                    "error": _result_summary(t.get("error")),
                    "root": tid == target_id,
                })
                if parent_id and parent_id in selected:
                    edges.append({"from": parent_id, "to": tid})
            nodes.sort(key=lambda n: (0 if n["root"] else 1, n["created_iso"], n["id"]))
            task_ids = {str(t.get("id")) for t in tasks if t.get("id")}
            cost = collect_cost(app_name=self.profile.name,
                                roles=self.profile.roles.keys(), task_ids=task_ids)
            round_cost = next((r for r in cost.get("rounds") or []
                               if str(r.get("round")) == round_id), None)
            by_task = (round_cost or {}).get("by_task") or {}
            for kind_node in nodes:
                kind_node["cost"] = by_task.get(str(kind_node.get("id") or ""))
            return {"ok": True, "task_id": target_id, "round": round_id,
                    "nodes": nodes, "edges": edges, "cost": round_cost,
                    "currency": cost.get("currency") or "CNY",
                    "window_hours": cost.get("window_hours")}

    def _local_graph(self, task: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(task.get("id") or "")
        node = {
            "id": tid, "capability": task.get("capability") or "",
            "action": task.get("action") or "", "state": task.get("state") or "",
            "agent_id": task.get("agent_id") or "", "parent": "",
            "round": task.get("round") or "",
            "created_iso": _iso(task.get("created")), "updated_iso": "",
            "summary": "", "error": _result_summary(task.get("error")),
            "root": True,
        }
        return {"ok": True, "task_id": tid, "round": node["round"] or tid,
                "nodes": [node], "edges": [], "cost": None, "currency": "CNY",
                "window_hours": 0}

    def _agent_view(self, agent, hub: Dict[str, Any], busy: Dict[str, Any]) -> Dict[str, Any]:
        d = self.profile.agent_view(agent)
        lives = [a for a in hub.get("agents") or [] if a.get("agent_id") == agent.id]
        live = lives[0] if lives else None
        alive_live = [a for a in lives if a.get("alive")]
        d["registered"] = bool(lives)
        d["alive"] = bool(alive_live)
        d["claims"] = {r: c for r, c in self._claims.items()
                       if c.get("agent") == agent.id}
        live_models: List[str] = []
        for a in alive_live:
            for m in a.get("models") or []:
                if m and str(m) not in live_models:
                    live_models.append(str(m))
        d["live"] = {
            "registered": bool(lives),
            "alive": bool(alive_live),
            "model": next((str(a.get("model") or "") for a in alive_live
                           if a.get("model")), ""),
            "model_kind": next((str(a.get("model_kind") or "") for a in alive_live
                                if a.get("model_kind")), ""),
            "models": live_models,
            "slots": sum(int(a.get("slots") or 1) for a in alive_live),
            "in_use": sum(int(a.get("in_use") or 0) for a in alive_live),
        }
        d["live"]["available_slots"] = max(
            0, d["live"]["slots"] - d["live"]["in_use"])
        d["slots"] = d["live"]["slots"]
        d["in_use"] = d["live"]["in_use"]
        d["available_slots"] = d["live"]["available_slots"]
        d["model"] = d["live"]["model"] or (d.get("model") or "")
        d["model_kind"] = d["live"]["model_kind"]
        d["live_models"] = live_models
        # 空闲不是只看进程在线：只在线的且手里没有「在跑/已认领」的角色，才叫可接活。
        states = {}
        kinds = set()
        models: Dict[str, Dict[str, Any]] = {}
        for name in agent.roles:
            role = self.profile.roles.get(name)
            if role is None:
                continue
            states[name] = ("busy" if name in busy
                            else ("claimed" if name in self._claims else "idle"))
            model = self.profile.effective_model(role)
            if model is not None:
                kinds.add(model.kind)
                models[model.key] = {"key": model.key, "kind": model.kind,
                                     "model": model.model}
        d["role_states"] = states
        # 前端 Agent 卡片 / 堆叠图 / 状态筛选读的都是 role_views[].state，而 profile
        # 口径的 role_view 不含运行态。这里与顶层 roles[]（_role_view）用同一套判定补齐，
        # 否则 Hub 未配置/未探测时堆叠图全算「空闲」，按「已认领/在跑」筛选会清空 Agent 卡片。
        for rv in d["role_views"]:
            rv["state"] = ("busy" if rv["name"] in busy
                           else ("claimed" if rv["name"] in self._claims else "idle"))
        d["model_kinds"] = sorted(kinds)
        d["models"] = list(models.values())
        d["idle"] = bool(d["alive"]) and bool(states) and all(
            s == "idle" for s in states.values())
        return d

    def _activity_rows(self, hub_tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Hub 历史任务 + 本面板本地任务，按角色活动合并（同一条 Hub 任务只出现一次）。"""
        hub_tasks = self._owned_hub_tasks(hub_tasks)
        hub_ids = {str(t.get("id")) for t in hub_tasks if t.get("id")}
        rows: List[Dict[str, Any]] = []
        for t in hub_tasks:
            params = t.get("params") if isinstance(t.get("params"), dict) else {}
            rows.append({
                "id": t.get("id"), "role": t.get("capability") or "",
                "action": t.get("action") or "", "agent_id": t.get("agent_id") or "",
                "state": t.get("state") or "", "created": t.get("created"),
                "created_iso": _iso(t.get("created")),
                "updated_iso": _iso(t.get("updated")),
                "round": params.get("_round") or "",
                "summary": _result_summary(t.get("result")),
                "error": _result_summary(t.get("error")),
                "source": "hub",
            })
        for t in self._tasks:
            hub_id = t.get("hub_task")
            if hub_id and str(hub_id) in hub_ids:
                continue
            rows.append({
                "id": t.get("id"), "role": t.get("capability") or "",
                "action": t.get("action") or "",
                "agent_id": t.get("agent_id") or "",
                "state": t.get("state") or "", "created": t.get("created"),
                "created_iso": _iso(t.get("created")),
                "updated_iso": "",
                "round": t.get("round") or "",
                "summary": "", "error": _result_summary(t.get("error")),
                "source": "panel",
            })
        rows.sort(key=lambda r: float(r.get("created") or 0), reverse=True)
        return rows

    def _role_view(self, role, hub: Dict[str, Any], busy: Dict[str, Any],
                   activities: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        d = self.profile.role_view(role)
        claim = self._claims.get(role.name)
        task = busy.get(role.name)
        activity = [a for a in (activities or []) if a.get("role") == role.name][:8]
        d["claim"] = dict(claim) if claim else None
        d["state"] = ("busy" if task else ("claimed" if claim else "idle"))
        d["running_task"] = ({"id": task.get("id"), "action": task.get("action"),
                              "agent_id": task.get("agent_id"), "state": task.get("state")}
                             if task else None)
        d["activity"] = activity
        d["last_activity"] = activity[0] if activity else None
        return d

    # ---------- 写：认领 / 释放 / 派活 / 建角色 ----------
    def claim(self, role_name: str, agent_id: str = "", owner: str = "") -> Dict[str, Any]:
        with self._lock:
            role = self.profile.roles.get(role_name)
            if role is None:
                return {"ok": False, "code": "role_missing",
                        "error": f"没有这个角色：{role_name!r}"}
            agent_id = agent_id or role.agent
            if agent_id and agent_id not in self.profile.agents:
                return {"ok": False, "code": "agent_missing",
                        "error": f"没有这个 Agent：{agent_id!r}"}
            cur = self._claims.get(role_name)
            # 同一 Agent 重复认领同一角色 = 幂等（页面重复点、两个标签页同时点）
            if cur and cur.get("agent") == agent_id:
                return {"ok": True, "role": role_name, "agent": agent_id, "idempotent": True}
            if agent_id:
                agent = self.profile.agents[agent_id]
                roles = [r for r in self.profile.roles.values() if r.agent == agent_id]
                if role.name not in [r.name for r in roles]:
                    return {"ok": False, "code": "not_in_agent",
                            "error": f"角色 {role_name!r} 不属于 Agent {agent_id!r}"}
                # 配额只数「别的角色」，否则第二次认领永远撞到自己
                inflight = sum(1 for name, c in self._claims.items()
                               if c.get("agent") == agent_id and name != role_name)
                if inflight >= int(agent.claim.get("max_inflight") or 1):
                    return {"ok": False, "code": "inflight_limit",
                            "error": (f"Agent {agent_id!r} 已达同时占用上限 "
                                      f"{agent.claim.get('max_inflight')}，先释放一个角色")}
            deployable = self.profile.deployable(role)
            if not deployable["ok"]:
                return {"ok": False, "code": deployable["code"],
                        "error": f"不可派活：{deployable['reason']}"}
            old_claims = copy.deepcopy(self._claims)
            self._claims[role_name] = {"agent": agent_id, "owner": owner or agent_id,
                                       "ts": _now()}
            try:
                self._save_state()
            except OSError as e:
                self._claims = old_claims
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"认领状态落盘失败：{e}"}
            return {"ok": True, "role": role_name, "agent": agent_id}

    def release(self, role_name: str) -> Dict[str, Any]:
        with self._lock:
            if role_name not in self._claims:
                return {"ok": True, "role": role_name, "released": False}
            old_claims = copy.deepcopy(self._claims)
            self._claims.pop(role_name, None)
            try:
                self._save_state()
            except OSError as e:
                self._claims = old_claims
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"释放状态落盘失败：{e}"}
            return {"ok": True, "role": role_name, "released": True}

    def dispatch(self, role_name: str, action: str = "", params: Optional[Dict[str, Any]] = None,
                 agent_id: str = "", model_kind: str = "",
                 idempotency_key: str = "", queued: bool = False) -> Dict[str, Any]:
        """派活：先判可派活（模型！），再落到 Hub；Hub 离线就进本地面板待认领队列。"""
        if queued:
            return self.enqueue_task({
                "role": role_name, "action": action, "params": params or {},
                "agent": agent_id, "model_kind": model_kind,
                "idempotency_key": idempotency_key,
            })
        with self._lock:
            idempotency_key = str(idempotency_key or "").strip()
            if idempotency_key:
                existing = next((t for t in self._tasks
                                 if t.get("idempotency_key") == idempotency_key), None)
                if existing:
                    return {"ok": True, "task": existing, "idempotent": True}
            role = self.profile.roles.get(role_name)
            if role is None:
                # profile 没登记的角色：只要 Hub 上有在线 Agent 真的注册了
                # 这个 capability/action，就允许直接派活；不再要求先补 YAML。
                return self._dispatch_live_only(
                    role_name, action, params, agent_id, model_kind,
                    idempotency_key)
            action = action or (role.actions[0] if role.actions else "")
            if action not in role.actions:
                return {"ok": False, "code": "action_missing",
                        "error": f"角色 {role_name!r} 不支持动作 {action!r}（可选：{role.actions}）"}
            deployable = self.profile.deployable(role)
            if not deployable["ok"]:
                return {"ok": False, "code": deployable["code"],
                        "error": f"不可派活：{deployable['reason']}"}
            model_kind = str(model_kind or "").strip().lower()
            if model_kind:
                if model_kind not in ("judge", "think"):
                    return {"ok": False, "code": "bad_request",
                            "error": "model_kind 只能是 judge / think"}
                actual = str((deployable.get("model") or {}).get("kind") or "")
                if actual != model_kind:
                    return {"ok": False, "code": "model_kind_mismatch",
                            "error": (f"任务要求 {model_kind} 模型，但角色 {role_name!r} "
                                      f"绑的是 {actual or '未配置'} 模型；"
                                      "不能把任务派到不对应的模型类型")}
            owner = agent_id or role.agent
            if owner and owner not in self.profile.agents:
                return {"ok": False, "code": "agent_missing",
                        "error": f"没有这个 Agent：{owner!r}"}
            if agent_id and role.agent and agent_id != role.agent:
                return {"ok": False, "code": "not_in_agent",
                        "error": f"角色 {role_name!r} 不属于 Agent {agent_id!r}"}
            # Hub 上真实的 Agent 进程 id 可能与 profile 里的团队 id 不同
            # （一个 worker 兼多组角色时就是这样）。先查在线席位：
            # - 目标团队真的在线且支持这个角色/动作：按 labels.agent_id 精确投递；
            # - 否则不拿团队 id 当硬标签，退回到按 capability/action 路由；
            # - 在线但没有任何席位支持：直接拒绝，不把任务丢出去等失败。
            live = self.hub.agents() if self.hub.configured else None
            target_label = owner
            if live is not None:
                supports = [a for a in live
                            if a.get("alive")
                            and any(str(r.get("name")) == role_name
                                    and action in (r.get("actions") or [])
                                    for r in (a.get("roles") or []))]
                if not supports:
                    return {"ok": False, "code": "agent_offline",
                            "error": (f"没有在线席位支持 {role_name}/{action}；"
                                      "先把对应的 Agent 进程接上 Hub")}
                live_ids = {str(a.get("agent_id") or "") for a in supports}
                if owner in live_ids:
                    target_label = owner
                else:
                    target_label = ""
            user_params = dict(params or {})
            # 一次派活 = 一轮（round）：模型调用账本按这个 id 归并，
            # 面板最后才能把「这一轮」各角色的花费加在一起。
            round_id = str(user_params.get("_round") or "round-" + uuid.uuid4().hex[:10])
            wire_params = dict(user_params)
            wire_params.setdefault("_round", round_id)
            wire_params["_app"] = self.profile.name
            idempotency_key = idempotency_key or ("panel-" + uuid.uuid4().hex[:12])
            task = {
                "id": "panel-" + uuid.uuid4().hex[:10], "capability": role_name,
                "action": action, "params": user_params, "agent_id": owner,
                "round": round_id,
                "state": "queued", "created": _now(), "source": "panel",
                "model": deployable["model"], "model_kind": model_kind,
                "requested_agent": agent_id, "routed_agent": target_label,
                "hub_task": None, "error": "",
                "idempotency_key": idempotency_key,
            }
            if self.hub.configured:
                try:
                    res = self._hub_submit(role_name, action, wire_params,
                                           target_label, idempotency_key)
                    task["hub_task"] = (res.get("task") or {}).get("id") or res.get("id")
                    task["state"] = (res.get("task") or {}).get("state") or "submitted"
                except Exception as e:
                    task["error"] = f"Hub 提交失败：{type(e).__name__}: {e}"
                    task["state"] = "queued"
            old_tasks = copy.deepcopy(self._tasks)
            self._tasks.append(task)
            try:
                self._save_state()
            except OSError as e:
                self._tasks = old_tasks
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"派活状态落盘失败：{e}",
                        "hub_task": task.get("hub_task"),
                        "idempotency_key": idempotency_key}
            return {"ok": True, "task": task}

    def _dispatch_live_only(self, role_name: str, action: str,
                            params: Optional[Dict[str, Any]],
                            agent_id: str, model_kind: str,
                            idempotency_key: str) -> Dict[str, Any]:
        """派给 Hub 在线、但 profile 未登记的角色（attach 自定义 Agent）。"""
        role_name = str(role_name or "").strip()
        action = str(action or "").strip()
        model_kind = str(model_kind or "").strip().lower()
        if str(getattr(self.profile, "kind", "") or "") in ("company", "park"):
            own_prefix = str(self.profile.name) + "/"
            if not role_name.startswith(own_prefix):
                return {"ok": False, "code": "role_missing",
                        "error": (f"角色 {role_name!r} 不属于当前公司/部门 "
                                  f"{self.profile.name!r}（需要 {own_prefix} 前缀）")}
        if model_kind and model_kind not in ("judge", "think"):
            return {"ok": False, "code": "bad_request",
                    "error": "model_kind 只能是 judge / think"}
        live = self.hub.agents() if self.hub.configured else None
        if live is None:
            return {"ok": False, "code": "role_missing",
                    "error": (f"profile 未登记角色 {role_name!r}，且 Hub 不可用/离线；"
                              "先接通 Hub 或把角色写进 profile")}
        alive = [a for a in live if a.get("alive")]
        role_agents = []
        available_actions: List[str] = []
        for a in alive:
            for r in a.get("roles") or []:
                if str(r.get("name") or "") != role_name:
                    continue
                role_agents.append(a)
                for act in r.get("actions") or []:
                    if str(act) not in available_actions:
                        available_actions.append(str(act))
        if not role_agents:
            return {"ok": False, "code": "role_missing",
                    "error": (f"没有这个角色：{role_name!r}"
                              "（profile 未登记，Hub 上也没有在线席位）")}
        if not action:
            action = available_actions[0] if available_actions else ""
        if action not in available_actions:
            return {"ok": False, "code": "action_missing",
                    "error": (f"角色 {role_name!r} 不支持动作 {action!r}"
                              f"（在线可选：{available_actions}）")}
        supports = []
        for a in role_agents:
            ok = any(str(r.get("name") or "") == role_name
                     and action in (r.get("actions") or [])
                     for r in (a.get("roles") or []))
            if ok:
                supports.append(a)
        if model_kind:
            supports = [a for a in supports
                        if str(a.get("model_kind") or "").strip().lower() == model_kind]
            if not supports:
                return {"ok": False, "code": "model_kind_mismatch",
                        "error": (f"任务要求 {model_kind} 模型，但在线席位里没有"
                                  f"同时支持 {role_name}/{action} 的 {model_kind} Agent")}
        target = ""
        if agent_id:
            target = str(agent_id)
            if not any(str(a.get("agent_id") or "") == target for a in supports):
                return {"ok": False, "code": "agent_missing",
                        "error": (f"在线 Agent {target!r} 不支持 {role_name}/{action}"
                                  + (f" 且模型类型为 {model_kind}" if model_kind else ""))}
        elif model_kind:
            # 指定了模型类型时必须挑一个符合类型的席位；没指定则交给 Hub
            # `_pick_agent` 按槽位/负载选，避免面板拿着旧快照重复钉同一台。
            best = sorted(supports, key=lambda a: (
                1 if int(a.get("available_slots") or 0) <= 0 else 0,
                -int(a.get("available_slots") or 0),
                int(a.get("in_use") or 0),
                str(a.get("agent_id") or "")))
            target = str(best[0].get("agent_id") or "") if best else ""
        chosen = next((a for a in supports
                       if not target or str(a.get("agent_id") or "") == target), {})
        model_info = {"key": "", "kind": str(chosen.get("model_kind") or model_kind or ""),
                      "model": str(chosen.get("model") or "")}
        user_params = dict(params or {})
        round_id = str(user_params.get("_round") or "round-" + uuid.uuid4().hex[:10])
        wire_params = dict(user_params)
        wire_params.setdefault("_round", round_id)
        wire_params["_app"] = self.profile.name
        idempotency_key = idempotency_key or ("panel-" + uuid.uuid4().hex[:12])
        task = {
            "id": "panel-" + uuid.uuid4().hex[:10], "capability": role_name,
            "action": action, "params": user_params, "agent_id": target or agent_id,
            "round": round_id, "state": "queued", "created": _now(),
            "source": "panel", "model": model_info, "model_kind": model_kind,
            "requested_agent": agent_id, "routed_agent": target,
            "hub_task": None, "error": "", "idempotency_key": idempotency_key,
            "live_only": True,
        }
        if self.hub.configured:
            try:
                res = self._hub_submit(role_name, action, wire_params,
                                       target, idempotency_key)
                task["hub_task"] = (res.get("task") or {}).get("id") or res.get("id")
                task["state"] = (res.get("task") or {}).get("state") or "submitted"
            except Exception as e:  # noqa: BLE001
                task["error"] = f"Hub 提交失败：{type(e).__name__}: {e}"
                task["state"] = "queued"
        old_tasks = copy.deepcopy(self._tasks)
        self._tasks.append(task)
        try:
            self._save_state()
        except OSError as e:
            self._tasks = old_tasks
            return {"ok": False, "code": "state_persist_failed",
                    "error": f"派活状态落盘失败：{e}",
                    "hub_task": task.get("hub_task"),
                    "idempotency_key": idempotency_key}
        return {"ok": True, "task": task}

    def _hub_submit(self, capability: str, action: str, params: Dict[str, Any],
                    agent_id: str, idempotency_key: str = "",
                    timeout_s: float = ORCH_TASK_TIMEOUT_S) -> Dict[str, Any]:
        """调用 HubProbe.submit；兼容测试桩里没有 idempotency_key 参数的 submit。"""
        # 归属标记由服务端强制写入，不信任客户端传入的 params._app。
        params = dict(params or {})
        params["_app"] = self.profile.name
        kwargs: Dict[str, Any] = {"idempotency_key": idempotency_key,
                                  "timeout_s": timeout_s}
        while True:
            try:
                return self.hub.submit(capability, action, params, agent_id,
                                       **kwargs)
            except TypeError as e:
                # 旧测试桩可能只认位置参数；新 HubProbe 才认这两个关键字。
                removed = False
                for key in ("idempotency_key", "timeout_s"):
                    if key in kwargs and key in str(e):
                        kwargs.pop(key)
                        removed = True
                        break
                if not removed:
                    raise

    def create_role(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """在面板上临时建一个角色：写 overlay（不动原 YAML），再重载 profile。"""
        name = str(payload.get("name") or "").strip()
        agent_id = str(payload.get("agent") or "").strip()
        actions = payload.get("actions") or []
        if isinstance(actions, str):
            actions = [a.strip() for a in actions.split(",") if a.strip()]
        if not name or not agent_id:
            return {"ok": False, "code": "bad_request", "error": "需要 name 与 agent"}
        if str(getattr(self.profile, "kind", "") or "") in ("company", "park"):
            own_prefix = str(self.profile.name) + "/"
            if not name.startswith(own_prefix):
                return {"ok": False, "code": "bad_request",
                        "error": (f"公司/部门角色必须带本公司前缀 {own_prefix}，"
                                  f"收到 {name!r}")}
        if name in self.profile.roles:
            return {"ok": False, "code": "role_exists", "error": f"角色已存在：{name!r}"}
        if agent_id not in self.profile.agents:
            return {"ok": False, "code": "agent_missing", "error": f"没有这个 Agent：{agent_id!r}"}
        if not actions:
            return {"ok": False, "code": "bad_request", "error": "actions 不能为空"}
        entry = {"name": name, "agent": agent_id, "actions": list(actions),
                 "title": str(payload.get("title") or name),
                 "description": str(payload.get("description") or "面板临时创建"),
                 "instances": 1}
        if payload.get("model"):
            entry["model"] = str(payload["model"])
        if payload.get("skills"):
            entry["skills"] = list(payload["skills"])
        if payload.get("knowledge"):
            entry["knowledge"] = list(payload["knowledge"])
        for field in ("want_to_do", "can_do"):
            value = payload.get(field)
            if isinstance(value, str):
                value = [x.strip() for x in value.split(",") if x.strip()]
            if isinstance(value, list) and value:
                entry[field] = [str(x) for x in value if str(x).strip()]
        with self._lock:
            overlay = self._overlay_file()
            prior_text: Optional[str] = None
            data = {}
            if overlay.exists():
                try:
                    prior_text = overlay.read_text(encoding="utf-8")
                    data = json.loads(prior_text) or {}
                except ValueError:
                    data = {}
            data.setdefault("roles", [])
            data["roles"] = [r for r in data["roles"] if r.get("name") != name] + [entry]
            try:
                overlay.parent.mkdir(parents=True, exist_ok=True)
                overlay.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
            except OSError as e:
                return {"ok": False, "code": "overlay_persist_failed",
                        "error": f"overlay 写入失败：{e}"}
            try:
                self.profile = load_profile(self.profile_path, overlay=str(overlay))
            except ProfileError as e:
                try:
                    if prior_text is None:
                        overlay.unlink(missing_ok=True)
                    else:
                        overlay.write_text(prior_text, encoding="utf-8")
                except OSError:
                    pass
                return {"ok": False, "code": "profile_invalid", "error": str(e)}
            agent = self.profile.agents.get(agent_id)
            if agent and name not in agent.roles:
                agent.roles.append(name)
            return {"ok": True, "role": self.profile.role_view(self.profile.roles[name]),
                    "overlay": str(overlay)}


    # ---------- 无模板编排：拆分 → 校验 → 按依赖派活 → 归并 ----------
    def catalog(self) -> List[Dict[str, Any]]:
        """当前可派能力目录（profile + Hub 在线注册 + 角色自我上报）。"""
        with self._lock:
            live = self.hub.agents() if self.hub.configured else None
            return build_catalog(self.profile, live or [])

    def orchestration(self, run_id: str) -> Dict[str, Any]:
        with self._lock:
            run = self._orchestrations.get(str(run_id))
            if run is None:
                return {"ok": False, "code": "run_missing",
                        "error": f"没有这个编排：{run_id!r}"}
            return {"ok": True, "run": copy.deepcopy(run)}

    def orchestrate(self, goal: str, params: Optional[Dict[str, Any]] = None,
                    template_id: str = "", planner=None, merger=None, *,
                    wait: bool = True, poll_interval: float = 0.15,
                    timeout_s: float = 300.0,
                    idempotency_key: str = "") -> Dict[str, Any]:
        """统一编排入口。

        - 给了 `template_id`：按原逻辑直接派给模板经理（不拆单）。
        - 没给模板：拆成经 `plan_graph` 校验的 DAG；按波次派给能力目录里的
          角色，全部收口后归并。规划/归并模型不可用时走明确的降级路径。
        """
        goal = str(goal or "").strip()
        params = dict(params or {})
        template_id = str(template_id or "").strip()
        if idempotency_key:
            with self._lock:
                existing = next((r for r in self._orchestrations.values()
                                 if r.get("idempotency_key") == idempotency_key), None)
                if existing:
                    return {"ok": True, "mode": existing.get("mode") or "template_less",
                            "run": copy.deepcopy(existing), "idempotent": True}
        if template_id:
            tpl = next((t for t in self.profile.tasks if t.id == template_id), None)
            if tpl is None:
                return {"ok": False, "code": "template_missing",
                        "error": f"没有这个模板：{template_id!r}"}
            merged = dict(tpl.params or {})
            merged.update(params)
            res = self.dispatch(tpl.capability, tpl.action, merged,
                                agent_id=tpl.agent or "", model_kind=tpl.model_kind or "",
                                idempotency_key=idempotency_key or
                                ("tpl-" + uuid.uuid4().hex[:12]))
            if not res.get("ok"):
                return res
            return {"ok": True, "mode": "template", "task": res["task"],
                    "idempotent": bool(res.get("idempotent"))}

        if not goal:
            return {"ok": False, "code": "bad_request", "error": "需要 goal 或 template_id"}
        round_id = str(params.get("_round") or ("round-orch-" + uuid.uuid4().hex[:10]))
        run_id = "orch-" + uuid.uuid4().hex[:10]
        with self._lock:
            live = self.hub.agents() if self.hub.configured else None
            catalog = build_catalog(self.profile, live or [])
        with usage_scope(app=self.profile.name, round=round_id,
                         task_id="planner-" + run_id,
                         capability="panel.planner", action="orchestrate"):
            split = split_goal(goal, catalog, planner)
        if not split.get("ok"):
            return split

        plan = split["plan"]
        verified = split["verified"]
        nodes: Dict[str, Dict[str, Any]] = {}
        for node in plan.get("nodes") or []:
            nid = str(node["id"])
            nodes[nid] = {
                "id": nid, "question": node.get("question") or node.get("produces") or "",
                "produces": node.get("produces") or nid,
                "capability": node.get("capability") or "",
                "action": node.get("action") or "",
                "params": dict(node.get("params") or {}),
                "depends_on": list(node.get("blocked_by") or []),
                "accept": node.get("accept"), "refute": node.get("refute"),
                "state": "pending", "task_id": None, "local_task_id": None,
                "agent_id": "", "result": None, "summary": "", "error": "",
                "idempotency_key": f"{run_id}:{nid}",
            }
        run = {
            "id": run_id, "goal": goal, "mode": "template_less",
            "state": "running", "created": _now(), "updated": _now(),
            "round": round_id,
            "plan": plan, "verified": verified,
            "plan_source": split.get("source") or "",
            "plan_degraded": bool(split.get("degraded")),
            "plan_reason": split.get("reason") or "",
            "waves": list(verified.get("waves") or []),
            "nodes": nodes, "output": "", "merge": None, "error": "",
            "idempotency_key": idempotency_key,
            "persistence_error": "",
        }
        with self._lock:
            old_orchs = copy.deepcopy(self._orchestrations)
            self._orchestrations[run_id] = run
            if len(self._orchestrations) > 50:
                for old_id in sorted(self._orchestrations,
                                     key=lambda k: float(
                                         self._orchestrations[k].get("created") or 0)
                                     )[:-50]:
                    self._orchestrations.pop(old_id, None)
            try:
                self._save_state()
            except OSError as e:
                self._orchestrations = old_orchs
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"编排状态落盘失败：{e}"}
        thread = threading.Thread(
            target=self._run_orchestration,
            args=(run_id, params, float(poll_interval), float(timeout_s), merger),
            name=f"panel-orch-{run_id}", daemon=True)
        thread.start()
        if not wait:
            with self._lock:
                return {"ok": True, "mode": "template_less",
                        "run": copy.deepcopy(self._orchestrations[run_id])}
        deadline = _now() + float(timeout_s) * max(2, len(verified.get("waves") or []) + 1)
        while _now() < deadline:
            thread.join(timeout=min(0.2, max(0.01, float(poll_interval))))
            with self._lock:
                cur = self._orchestrations.get(run_id) or {}
                if cur.get("state") in ("succeeded", "partial", "failed", "planned",
                                        "cancelled"):
                    return {"ok": cur.get("state") in ("succeeded", "partial",
                                                       "planned"),
                            "mode": "template_less", "run": copy.deepcopy(cur)}
            if not thread.is_alive():
                break
        with self._lock:
            cur = copy.deepcopy(self._orchestrations.get(run_id) or {})
        return {"ok": cur.get("state") in ("succeeded", "partial", "planned"),
                "mode": "template_less", "run": cur}

    def _save_orchestration(self, run_id: str) -> None:
        with self._lock:
            try:
                self._save_state()
                if run_id in self._orchestrations:
                    self._orchestrations[run_id]["persistence_error"] = ""
            except OSError as e:
                if run_id in self._orchestrations:
                    self._orchestrations[run_id]["persistence_error"] = str(e)

    def _run_orchestration(self, run_id: str, user_params: Dict[str, Any],
                           poll_interval: float, timeout_s: float,
                           merger=None) -> None:
        try:
            with self._lock:
                run = self._orchestrations.get(run_id)
                if run is None:
                    return
                plan = copy.deepcopy(run["plan"])
                waves = [list(w) for w in run.get("waves") or []]
                goal = run.get("goal") or ""
                round_id = run.get("round") or ""
            hub_snap: Dict[str, Any] = {"configured": self.hub.configured,
                                        "online": False, "error": ""}
            for attempt in range(3):
                try:
                    hub_snap = self.hub.snapshot()
                    if hub_snap.get("online"):
                        break
                except Exception as e:  # noqa: BLE001
                    hub_snap = {"configured": self.hub.configured, "online": False,
                                "error": f"{type(e).__name__}: {e}"}
                if attempt < 2:
                    time.sleep(0.4)
            if not self.hub.configured or not hub_snap.get("online"):
                with self._lock:
                    run = self._orchestrations.get(run_id)
                    if run is not None:
                        run["state"] = "planned"
                        run["note"] = ("Hub 离线，计划已生成并保存，尚未派发"
                                       + (f"：{hub_snap.get('error')}"
                                          if hub_snap.get("error") else ""))
                        run["updated"] = _now()
                self._save_orchestration(run_id)
                return

            # 逐波执行：同层并行提交，等本层节点全部终态后再进入下一层。
            for wave in waves:
                with self._lock:
                    run = self._orchestrations[run_id]
                    nodes = run["nodes"]
                    for nid in wave:
                        node = nodes[nid]
                        deps = node.get("depends_on") or []
                        bad = [d for d in deps
                               if nodes.get(d, {}).get("state") != "succeeded"]
                        if bad:
                            node["state"] = "skipped"
                            node["error"] = "依赖未成功：" + ", ".join(bad)
                    self._save_orchestration(run_id)
                    runnable = [nid for nid in wave
                                if nodes[nid].get("state") == "pending"]
                for nid in runnable:
                    self._submit_orch_node(run_id, nid, user_params, round_id)
                if not runnable:
                    continue
                hub_ids = []
                with self._lock:
                    nodes = self._orchestrations[run_id]["nodes"]
                    for nid in runnable:
                        node = nodes[nid]
                        if node.get("state") == "running" and node.get("task_id"):
                            hub_ids.append((nid, str(node["task_id"])))
                deadline = _now() + max(0.05, timeout_s)
                pending = {nid: tid for nid, tid in hub_ids}
                while pending and _now() < deadline:
                    changed = False
                    for nid, tid in list(pending.items()):
                        task = self._lookup_hub_task(tid)
                        if task is None:
                            continue
                        st = str(task.get("state") or "")
                        if st in TERMINAL:
                            with self._lock:
                                node = self._orchestrations[run_id]["nodes"][nid]
                                node["task_id"] = str(task.get("id") or tid)
                                node["agent_id"] = str(task.get("agent_id") or "")
                                node["result"] = task.get("result")
                                node["summary"] = _result_summary(task.get("result"))
                                if st == "succeeded":
                                    node["state"] = "succeeded"
                                    node["error"] = ""
                                else:
                                    node["state"] = "failed"
                                    node["error"] = _result_summary(
                                        task.get("error")) or f"任务状态：{st}"
                                node["finished"] = _now()
                                changed = True
                            pending.pop(nid, None)
                            self._record_agent_task_usage(run_id, node, task)
                        else:
                            with self._lock:
                                node = self._orchestrations[run_id]["nodes"][nid]
                                if node.get("state") != "running":
                                    node["state"] = "running"
                                if task.get("agent_id"):
                                    node["agent_id"] = str(task.get("agent_id"))
                    if changed:
                        self._save_orchestration(run_id)
                    if pending:
                        time.sleep(max(0.01, poll_interval))
                if pending:
                    with self._lock:
                        nodes = self._orchestrations[run_id]["nodes"]
                        for nid in pending:
                            node = nodes[nid]
                            if node.get("state") == "running":
                                node["state"] = "timeout"
                                node["error"] = f"等待任务结果超时（{timeout_s}s）"
                                node["finished"] = _now()
                    self._save_orchestration(run_id)

            with self._lock:
                run = self._orchestrations[run_id]
                nodes = run["nodes"]
                node_results = {
                    nid: {"state": n.get("state"), "summary": n.get("summary"),
                          "result": n.get("result"), "error": n.get("error")}
                    for nid, n in nodes.items()
                }
                goal = run.get("goal") or ""
                run_round = str(run.get("round") or "")
            with usage_scope(app=self.profile.name, round=run_round,
                             task_id="merger-" + run_id,
                             capability="panel.merger", action="orchestrate"):
                merged = merge_results(goal, plan, node_results, merger)
            with self._lock:
                run = self._orchestrations[run_id]
                states = [n.get("state") for n in run["nodes"].values()]
                if states and all(s == "succeeded" for s in states):
                    final_state = "succeeded"
                elif any(s == "succeeded" for s in states):
                    final_state = "partial"
                else:
                    final_state = "failed"
                run["output"] = merged.get("output") or ""
                run["merge"] = {"source": merged.get("source"),
                                "degraded": merged.get("degraded"),
                                "reason": merged.get("reason") or ""}
                run["state"] = final_state
                run["updated"] = _now()
                if final_state == "failed":
                    errs = [f"{nid}: {n.get('error')}" for nid, n in run["nodes"].items()
                            if n.get("error")]
                    run["error"] = "；".join(errs[:5]) or "所有节点均未成功"
            self._save_orchestration(run_id)
        except Exception as e:  # noqa: BLE001 - 后台线程必须收敛状态，不能静默挂死
            with self._lock:
                run = self._orchestrations.get(run_id)
                if run is not None:
                    run["state"] = "failed"
                    run["error"] = f"编排执行异常：{type(e).__name__}: {e}"
                    run["updated"] = _now()
            self._save_orchestration(run_id)

    def _record_agent_task_usage(self, run_id: str, node: Dict[str, Any],
                                 task: Dict[str, Any]) -> None:
        """外部 Agent 任务把 token usage 放在结果里；Panel 统一记回本轮账本。"""
        if not str(node.get("capability") or "").endswith("/agent"):
            return
        result = task.get("result")
        if not isinstance(result, dict):
            return
        usage = result.get("usage")
        if not isinstance(usage, dict) or not usage:
            return
        model = str(result.get("model") or "")
        if not model:
            return
        run = self._orchestrations.get(run_id) or {}
        try:
            usage_store.record({
                "model": model, "caller": "dsh.agent", "profile": "dsh-agent",
                "capability": str(node.get("capability") or ""),
                "action": str(node.get("action") or ""), "ok": True,
                "degraded": False, "task_id": str(task.get("id") or ""),
                "agent_id": str(task.get("agent_id") or ""),
                "round": str(run.get("round") or ""),
                "app": self.profile.name, "usage": dict(usage),
            })
        except Exception:
            pass

    def _submit_orch_node(self, run_id: str, nid: str,
                          user_params: Dict[str, Any], round_id: str) -> None:
        with self._lock:
            run = self._orchestrations[run_id]
            node = run["nodes"][nid]
            capability = node.get("capability") or ""
            action = node.get("action") or ""
            node_params = dict(user_params)
            node_params.update(node.get("params") or {})
            node_params["_round"] = round_id
            node_params["_app"] = self.profile.name
            node_params["_orchestrate"] = run_id
            node_params["_node"] = nid
            idem = node.get("idempotency_key") or f"{run_id}:{nid}"
            _inject_chain_scope_params(
                run.get("nodes") or {}, node, node_params,
                str(run.get("goal") or ""))
            _inject_generic_orch_params(
                run.get("nodes") or {}, node, node_params,
                str(run.get("goal") or ""))
        if capability in self.profile.roles:
            res = self.dispatch(capability, action, node_params,
                                idempotency_key=idem)
            task = res.get("task") if res.get("ok") else None
            with self._lock:
                run = self._orchestrations[run_id]
                node = run["nodes"][nid]
                if not res.get("ok"):
                    node["state"] = "failed"
                    node["error"] = str(res.get("error") or res.get("code") or "派发失败")
                    node["finished"] = _now()
                    return
                node["local_task_id"] = task.get("id")
                node["task_id"] = task.get("hub_task") or task.get("id")
                node["agent_id"] = task.get("agent_id") or ""
                node["params"] = node_params
                if task.get("error"):
                    node["state"] = "failed"
                    node["error"] = task["error"]
                    node["finished"] = _now()
                else:
                    node["state"] = "running"
                    node["started"] = _now()
            self._save_orchestration(run_id)
            return

        # Hub 在线但 profile 未登记的角色：按实测在线席位直接派。
        live = self.hub.agents() or []
        supports = [a for a in live if a.get("alive")
                    and any(str(r.get("name")) == capability
                            and action in (r.get("actions") or [])
                            for r in (a.get("roles") or []))]
        if not supports:
            with self._lock:
                node = self._orchestrations[run_id]["nodes"][nid]
                node["state"] = "failed"
                node["error"] = f"没有在线席位支持 {capability}/{action}"
                node["finished"] = _now()
            self._save_orchestration(run_id)
            return
        supports.sort(key=lambda a: (
            1 if int(a.get("available_slots") or 0) <= 0 else 0,
            -int(a.get("available_slots") or 0),
            int(a.get("in_use") or 0)))
        target = str(supports[0].get("agent_id") or "")
        task: Dict[str, Any] = {
            "id": "panel-" + uuid.uuid4().hex[:10], "capability": capability,
            "action": action, "params": node_params, "agent_id": target,
            "round": round_id, "state": "queued", "created": _now(),
            "source": "panel-orchestrate", "model": None, "model_kind": "",
            "requested_agent": target, "routed_agent": target,
            "hub_task": None, "error": "", "idempotency_key": idem,
        }
        try:
            res = self._hub_submit(capability, action, node_params, target, idem)
            task["hub_task"] = (res.get("task") or {}).get("id") or res.get("id")
            task["state"] = (res.get("task") or {}).get("state") or "submitted"
        except Exception as e:  # noqa: BLE001
            task["error"] = f"Hub 提交失败：{type(e).__name__}: {e}"
        with self._lock:
            old_tasks = copy.deepcopy(self._tasks)
            self._tasks.append(task)
            try:
                self._save_state()
            except OSError as e:
                self._tasks = old_tasks
                node = self._orchestrations[run_id]["nodes"][nid]
                node["state"] = "failed"
                node["error"] = f"派活状态落盘失败：{e}"
                node["finished"] = _now()
                self._save_orchestration(run_id)
                return
            node = self._orchestrations[run_id]["nodes"][nid]
            node["local_task_id"] = task["id"]
            node["task_id"] = task.get("hub_task") or task["id"]
            node["params"] = node_params
            if task.get("error"):
                node["state"] = "failed"
                node["error"] = task["error"]
                node["finished"] = _now()
            else:
                node["state"] = "running"
                node["started"] = _now()
        self._save_orchestration(run_id)

    def _lookup_hub_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        if not task_id:
            return None
        getter = getattr(self.hub, "task", None)
        if callable(getter):
            try:
                task = getter(task_id)
                if isinstance(task, dict) and task.get("id"):
                    return task
            except Exception:
                pass
        try:
            snap = self.hub.snapshot()
        except Exception:
            return None
        for t in snap.get("tasks") or []:
            if str(t.get("id") or "") == str(task_id):
                return t
        return None

    def _overlay_file(self) -> Path:
        if self.overlay_path:
            return Path(self.overlay_path).expanduser()
        src = Path(self.profile_path).expanduser()
        return src.with_suffix(".overlay.json")

    def reload(self) -> Dict[str, Any]:
        new_profile = load_profile(self.profile_path, overlay=self.overlay_path or None)
        with self._lock:
            was_running = bool(self._queue_worker and self._queue_worker.alive)
            if was_running:
                # 等旧 worker 完成当前 tick（Hub I/O 可能到 10s）；即使超时，
                # tick 锁 + generation 也保证新旧 worker 不会并跑。
                self.stop_queue_worker(timeout=12.0)
            old_queue = self.queue
            self.profile = new_profile
            self._queue_error = ""
            self.queue = None
            self._init_task_queue()
            if old_queue is not None and old_queue is not self.queue:
                try:
                    old_queue.close()
                except Exception:  # noqa: BLE001
                    pass
            if was_running and self.queue is not None:
                self.start_queue_worker()
            return {"ok": True, "counts": self.profile.counts()}

    # ---------- 接入 Hub / 团队模板 / 外部绑定器 ----------
    def connect_hub(self, url: str, token: str = "") -> Dict[str, Any]:
        """面板上填 Hub URL（+ token）并尝试接通。

        只持久化 URL，token 只留在进程内存里；接口和状态文件都不会回显明文 token。
        已配置同 URL 时可只更新 token；token 留空则保留当前内存里的 token。
        """
        new_url = str(url or "").strip().rstrip("/")
        if not new_url:
            return {"ok": False, "code": "bad_request", "error": "需要 Hub URL"}
        if not (new_url.startswith("http://") or new_url.startswith("https://")):
            return {"ok": False, "code": "bad_request",
                    "error": "Hub URL 需要以 http:// 或 https:// 开头"}
        new_token = str(token or "").strip() or str(getattr(self.hub, "token", "") or "")
        with self._lock:
            old_url = self._hub_url
            old_hub = self.hub
            old_hub_url = getattr(old_hub, "url", "")
            old_hub_token = getattr(old_hub, "token", "")
            self._hub_url = new_url
            if hasattr(old_hub, "url") and hasattr(old_hub, "token"):
                old_hub.url = new_url
                old_hub.token = new_token
                if hasattr(old_hub, "offline"):
                    old_hub.offline = False
            else:
                self.hub = HubProbe(url=new_url, token=new_token)
            try:
                self._save_state()
            except OSError as e:
                self._hub_url = old_url
                self.hub = old_hub
                if hasattr(old_hub, "url"):
                    old_hub.url = old_hub_url
                    old_hub.token = old_hub_token
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"Hub 配置落盘失败：{e}"}
            probe = self.hub.snapshot()
            return {"ok": True, "hub": {
                "configured": bool(probe.get("configured")),
                "online": bool(probe.get("online")),
                "offline": bool(probe.get("offline")),
                "error": probe.get("error") or "",
                "url": new_url,
                "token_set": bool(new_token),
                "agents_alive": sum(1 for a in probe.get("agents") or []
                                    if a.get("alive")),
            }}

    def teams(self, profile_paths: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """可接入的团队模板目录（来自 profile YAML），带在线状态与 attach 命令。"""
        with self._lock:
            live = self.hub.agents() if self.hub.configured else None
            paths = list(profile_paths) if profile_paths else \
                sibling_profile_paths(self.profile_path)
            if self.profile_path not in paths:
                paths.insert(0, self.profile_path)
            return discover_teams(
                paths, hub_url=str(getattr(self.hub, "url", "") or self._hub_url),
                live_agents=live or [],
                registered=self._registered_teams,
                agent_presets={k: dict(v) for k, v in self._agent_presets.items()},
                agent_commands={k: dict(v) for k, v in self._agent_commands.items()})

    def register_team(self, team_id: str,
                      profile_paths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """登记一个团队模板（只记录选择）；真正在线仍需在各机器跑 attach 命令。"""
        team_id = str(team_id or "").strip()
        if not team_id:
            return {"ok": False, "code": "bad_request", "error": "需要 team id"}
        with self._lock:
            teams = self.teams(profile_paths)
            team = next((t for t in teams if t["id"] == team_id), None)
            if team is None:
                return {"ok": False, "code": "team_missing",
                        "error": f"没有这个团队模板：{team_id!r}"}
            if team_id in self._registered_teams:
                team["registered"] = True
                return {"ok": True, "team": team, "idempotent": True,
                        "note": "团队已登记；Agent 进程需运行 attach 命令后才会在线"}
            old = list(self._registered_teams)
            self._registered_teams.append(team_id)
            try:
                self._save_state()
            except OSError as e:
                self._registered_teams = old
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"团队登记落盘失败：{e}"}
            team["registered"] = True
            return {"ok": True, "team": team,
                    "note": ("团队模板已登记。在对应机器复制各 Agent 的 attach 命令"
                             "（可选 Claude Code / Codex / OpenClaw 龙虾 / Hermes / DSH / 自定义）"
                             "运行后才会注册上线；面板不能替远端进程启动")}

    def set_agent_attach(self, team_id: str, agent_id: str, *,
                         preset: str = "", command: Optional[str] = None,
                         profile_paths: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """保存某个 Agent 的接入运行时预设 / 自定义命令，并返回更新后的团队卡片。"""
        team_id = str(team_id or "").strip()
        agent_id = str(agent_id or "").strip()
        if not team_id or not agent_id:
            return {"ok": False, "code": "bad_request",
                    "error": "需要 team_id 和 agent_id"}
        from ..external import resolve_attach_preset
        pid = str(preset or "").strip()
        if pid:
            try:
                pid, _meta = resolve_attach_preset(pid)
            except ValueError as e:
                return {"ok": False, "code": "bad_request", "error": str(e)}
        else:
            old_pid = self._agent_presets.get(team_id, {}).get(agent_id, "")
            pid = old_pid or "claude"
        cmd = None if command is None else str(command).strip()
        if "--token" in str(cmd or ""):
            return {"ok": False, "code": "bad_request",
                    "error": "自定义命令不要写 --token 明文；token 由 attach 从 $MULTI_AGENT_TOKEN 读取"}
        if pid == "custom" and not cmd and command is not None:
            return {"ok": False, "code": "bad_request",
                    "error": "自定义接入需要填写命令"}
        with self._lock:
            teams = self.teams(profile_paths)
            team = next((t for t in teams if t["id"] == team_id), None)
            if team is None:
                return {"ok": False, "code": "team_missing",
                        "error": f"没有这个团队模板：{team_id!r}"}
            if not any(a["id"] == agent_id for a in team.get("agents") or []):
                return {"ok": False, "code": "agent_missing",
                        "error": f"团队 {team_id!r} 里没有 Agent {agent_id!r}"}
            old_presets = {k: dict(v) for k, v in self._agent_presets.items()}
            old_commands = {k: dict(v) for k, v in self._agent_commands.items()}
            self._agent_presets.setdefault(team_id, {})[agent_id] = pid
            if command is not None:
                if cmd:
                    self._agent_commands.setdefault(team_id, {})[agent_id] = cmd
                else:
                    self._agent_commands.get(team_id, {}).pop(agent_id, None)
            try:
                self._save_state()
            except OSError as e:
                self._agent_presets = old_presets
                self._agent_commands = old_commands
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"接入预设落盘失败：{e}"}
            updated = next((t for t in self.teams(profile_paths)
                            if t["id"] == team_id), None) or team
            agent = next((a for a in updated.get("agents") or []
                          if a["id"] == agent_id), {})
            return {"ok": True, "team": updated, "agent": agent,
                    "preset": agent.get("attach_preset", pid),
                    "attach_command": agent.get("attach_command", ""),
                    "note": f"{agent_id} 接入方式已保存为 {agent.get('attach_preset', pid)}"}

    def remove_agent(self, agent_id: str, team_id: str = "") -> Dict[str, Any]:
        """从面板移除/解绑一个 Agent：Hub 拉黑 + 清掉本地接入记录与认领。

        远端 attach 进程会通过心跳/收件箱收到 agent_removed 并自行退出；
        重新绑定同一 id 时，再次运行 attach 会带 reclaim 自动解除拉黑。
        """
        agent_id = str(agent_id or "").strip()
        team_id = str(team_id or "").strip()
        if not agent_id:
            return {"ok": False, "code": "bad_request", "error": "需要 agent_id"}
        with self._lock:
            hub_res: Dict[str, Any] = {}
            if self.hub.configured:
                try:
                    hub_res = self.hub.revoke(agent_id)
                except Exception as e:  # noqa: BLE001
                    return {"ok": False, "code": "hub_error",
                            "error": f"Hub 移除失败：{type(e).__name__}: {e}"}
                if not hub_res.get("ok", True):
                    return {"ok": False, "code": "hub_error",
                            "error": str(hub_res.get("error") or "Hub 拒绝移除")}
            old_presets = {k: dict(v) for k, v in self._agent_presets.items()}
            old_commands = {k: dict(v) for k, v in self._agent_commands.items()}
            old_claims = dict(self._claims)
            for tid in list(self._agent_presets):
                self._agent_presets[tid].pop(agent_id, None)
                if not self._agent_presets[tid]:
                    self._agent_presets.pop(tid, None)
            for tid in list(self._agent_commands):
                self._agent_commands[tid].pop(agent_id, None)
                if not self._agent_commands[tid]:
                    self._agent_commands.pop(tid, None)
            self._claims = {r: c for r, c in self._claims.items()
                            if c.get("agent") != agent_id}
            try:
                self._save_state()
            except OSError as e:
                self._agent_presets = old_presets
                self._agent_commands = old_commands
                self._claims = old_claims
                return {"ok": False, "code": "state_persist_failed",
                        "error": f"移除状态落盘失败：{e}"}
            return {"ok": True, "agent_id": agent_id, "team_id": team_id,
                    "hub": hub_res,
                    "note": ("已从 Hub 移除；远端 attach 进程收到 agent_removed "
                             "后会自行退出。重新绑定同一 id 时再跑 attach 即可。")}
