"""Agent 侧 SDK：注册能力清单、心跳、长轮询取任务、本地执行、回传结果。

关键点：Agent 只发起**出站** HTTP 请求（register / heartbeat / inbox / result），
不需要公网入口，所以内网、家里、K8s Pod 都能接进来。
"""

from __future__ import annotations

import json
import socket
import threading
import time
import traceback
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from . import protocol

Handler = Callable[[Dict[str, Any], Dict[str, Any]], Any]


class HubError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code


class HubClient:
    def __init__(self, base_url: str, token: Optional[str] = None, timeout: float = 10):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    # ---------- HTTP ----------
    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
                 timeout: Optional[float] = None) -> Any:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json; charset=utf-8")
        if self.token:
            req.add_header("X-Hub-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")
            code = None
            try:
                code = (json.loads(detail).get("error") or {}).get("code")
            except ValueError:
                pass
            raise HubError(f"{method} {path} -> {e.code}: {detail[:300]}", e.code, code) from None
        except urllib.error.URLError as e:
            raise HubError(f"{method} {path} 连接失败：{e.reason}") from None
        except socket.timeout:
            raise HubError(f"{method} {path} 超时") from None

    # ---------- API ----------
    def register(self, agent_id: str, roles: List[Dict[str, Any]],
                 endpoint: str = "", labels: Optional[Dict[str, Any]] = None,
                 ttl_s: float = 60, model: str = "", model_kind: str = "",
                 models: Optional[List[str]] = None,
                 slots: Optional[int] = None,
                 meta: Optional[Dict[str, Any]] = None,
                 reclaim: bool = False) -> Dict[str, Any]:
        msg = protocol.envelope("register", agent_id=agent_id, roles=roles,
                                endpoint=endpoint, labels=labels or {}, ttl_s=ttl_s,
                                model=model, model_kind=model_kind,
                                models=list(models or []),
                                slots=int(slots or 1),
                                meta=dict(meta or {}),
                                reclaim=bool(reclaim))
        return self._request("POST", "/v1/register", msg)

    def heartbeat(self, agent_id: str) -> Dict[str, Any]:
        return self._request("POST", "/v1/heartbeat",
                             protocol.envelope("heartbeat", agent_id=agent_id))

    def inbox(self, agent_id: str, wait: float = 20) -> Optional[Dict[str, Any]]:
        path = f"/v1/agents/{agent_id}/inbox?wait={max(0.0, min(wait, 30.0))}"
        return self._request("GET", path, timeout=(wait + 10))

    def submit(self, capability: str, action: str, params: Optional[Dict[str, Any]] = None,
               timeout_s: float = 60, wait: bool = False, max_retries: int = 0,
               idempotency_key: Optional[str] = None,
               labels: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        p = dict(params or {})
        # 嵌套派活自动挂在当前任务下面，并继承同一轮（round）/应用，
        # 面板的 DAG 和费用才能把「经理往下分」的整棵树连起来。
        try:
            from .observability.usage_context import current
            ctx = current()
            if ctx.get("task_id"):
                p.setdefault("_parent", ctx["task_id"])
            if ctx.get("round"):
                p.setdefault("_round", ctx["round"])
            if ctx.get("app"):
                p.setdefault("_app", ctx["app"])
        except Exception:  # noqa: BLE001 - 观测上下文不能拦住派活
            pass
        return self._request("POST", "/v1/tasks", {
            "capability": capability, "action": action, "params": p,
            "timeout_s": timeout_s, "wait": wait, "max_retries": max_retries,
            "idempotency_key": idempotency_key, "labels": labels or {},
        }, timeout=timeout_s + 20 if wait else None)

    def task(self, task_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/v1/tasks/{task_id}")

    def trace(self, task_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/v1/tasks/{task_id}/trace")

    def tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self._request("GET", f"/v1/tasks?limit={limit}").get("tasks", [])

    def agents(self) -> Dict[str, Any]:
        return self._request("GET", "/v1/agents")

    def result(self, task_id: str, agent_id: str, ok: bool,
               result: Any = None, error: Optional[Dict[str, Any]] = None,
               duration_ms: Optional[int] = None) -> Dict[str, Any]:
        return self._request("POST", f"/v1/tasks/{task_id}/result",
                             protocol.result_message(task_id, agent_id, ok, result, error, duration_ms))

    def cancel(self, task_id: str) -> Dict[str, Any]:
        return self._request("POST", f"/v1/tasks/{task_id}/cancel",
                             protocol.envelope("cancel", task_id=task_id))

    def deregister(self, agent_id: str) -> Dict[str, Any]:
        return self._request("DELETE", f"/v1/agents/{agent_id}")


class AgentRuntime:
    """一个 Agent 进程：可绑多个角色，每个角色多个动作。

    用法::

        rt = AgentRuntime("http://hub:8787", "agent-a",
                          roles=[{"name": "A", "actions": ["build_sheet"]}])
        rt.add_handler("A", "build_sheet", lambda params, ctx: {...})
        rt.start()
        ...
        rt.stop()
    """

    def __init__(self, hub_url: str, agent_id: str, roles: List[Dict[str, Any]],
                 token: Optional[str] = None, concurrency: int = 2, poll_wait: float = 20,
                 ttl_s: float = 60, heartbeat_interval: Optional[float] = None,
                 labels: Optional[Dict[str, Any]] = None, endpoint: str = "",
                 model: str = "", model_kind: str = "",
                 models: Optional[List[str]] = None,
                 slots: Optional[int] = None,
                 meta: Optional[Dict[str, Any]] = None):
        self.client = HubClient(hub_url, token=token)
        self.agent_id = agent_id
        self.roles = [protocol.validate_role(r) for r in roles]
        self.concurrency = max(1, int(concurrency))
        # 可派并发槽位默认等于本地 worker 线程数；显式传 slots 可覆盖（比如
        # 多个 worker 共享同一个模型配额时按真实配额上报）。
        self.slots = max(1, int(slots if slots is not None else self.concurrency))
        self.model = str(model or "")
        self.model_kind = str(model_kind or "")
        self.models = [str(x) for x in (models or []) if str(x).strip()]
        self.meta = dict(meta or {})
        self.poll_wait = max(1.0, min(float(poll_wait), 30.0))
        self.ttl_s = max(5.0, min(float(ttl_s), 600.0))
        self.heartbeat_interval = heartbeat_interval or max(5.0, self.ttl_s / 3)
        self.labels = labels or {}
        # ★ 本 agent 的 id 也打进 labels，方便协调者用 labels 定向派活
        #   （hub.submit(labels={"agent_id": "xxx"}) 只投给这一台）
        self.labels.setdefault("agent_id", agent_id)
        self.endpoint = endpoint
        self._handlers: Dict[tuple[str, str], Handler] = {}
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._started = False
        self.last_error: Optional[str] = None

    @property
    def stopped(self) -> bool:
        """被面板移除 / 本地停止后为 True；attach 主循环据此退出。"""
        return self._stop.is_set()

    # ---------- 注册动作 ----------
    def add_handler(self, capability: str, action: str, fn: Handler) -> "AgentRuntime":
        self._handlers[(capability, action)] = fn
        return self

    def handlers(self) -> Dict[tuple[str, str], Handler]:
        return dict(self._handlers)

    def manifest(self) -> List[Dict[str, Any]]:
        """只登记有 handler 的动作，避免 Hub 把活派给空壳。"""
        out = []
        for role in self.roles:
            actions = [a for a in role["actions"] if (role["name"], a) in self._handlers]
            if actions:
                out.append({"name": role["name"], "actions": actions,
                            "description": role.get("description", ""),
                            "want_to_do": list(role.get("want_to_do") or []),
                            "can_do": list(role.get("can_do") or [])})
        return out

    # ---------- 生命周期 ----------
    def start(self) -> Dict[str, Any]:
        if self._started:
            return {"ok": True, "already": True}
        manifest = self.manifest()
        if not manifest:
            raise RuntimeError("没有注册任何 handler：角色动作表为空")
        resp = self._register_with_retry(manifest, reclaim=True)
        self._started = True
        self._threads.append(threading.Thread(target=self._heartbeat_loop,
                                              name=f"hb-{self.agent_id}", daemon=True))
        for i in range(self.concurrency):
            self._threads.append(threading.Thread(target=self._worker,
                                                  args=(i,), name=f"w{i}-{self.agent_id}",
                                                  daemon=True))
        for t in self._threads:
            t.start()
        return resp

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        try:
            self.client.deregister(self.agent_id)
        except HubError:
            pass
        self._started = False

    def _register_with_retry(self, manifest: List[Dict[str, Any]], attempts: int = 5,
                             reclaim: bool = False) -> Dict[str, Any]:
        last = None
        for i in range(attempts):
            try:
                return self.client.register(
                    self.agent_id, manifest,
                    endpoint=self.endpoint, labels=self.labels,
                    ttl_s=self.ttl_s, model=self.model,
                    model_kind=self.model_kind, models=self.models,
                    slots=self.slots, meta=self.meta, reclaim=reclaim)
            except HubError as e:
                if e.code == "agent_removed":
                    raise
                last = e
                time.sleep(min(5, 0.5 * (2 ** i)))
        raise HubError(f"注册失败（{attempts} 次）：{last}")

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_interval):
            try:
                self.client.heartbeat(self.agent_id)
            except HubError as e:
                self.last_error = str(e)
                if e.code == "agent_removed":
                    self._stop.set()
                    return
                if e.status == 404:
                    try:
                        self._register_with_retry(self.manifest())
                    except HubError as e2:
                        self.last_error = str(e2)
                        if e2.code == "agent_removed":
                            self._stop.set()
                            return
                # 网络抖动就等下一拍，不退出

    # ---------- 执行 ----------
    def _worker(self, index: int) -> None:
        while not self._stop.is_set():
            try:
                msg = self.client.inbox(self.agent_id, wait=self.poll_wait)
            except HubError as e:
                self.last_error = str(e)
                if e.code == "agent_removed":
                    self._stop.set()
                    return
                self._stop.wait(2)
                continue
            if not msg:
                continue
            self._handle(msg)

    def _handle(self, msg: Dict[str, Any]) -> None:
        task_id = msg.get("task_id", "")
        capability = msg.get("capability", "")
        action = msg.get("action", "")
        params = dict(msg.get("params") or {})
        harness_meta = params.pop("_harness", None)
        # 面板派活时写进来的内部字段：不进 handler 参数，只用于记账归属。
        round_id = str(params.pop("_round", "") or task_id)
        app_id = str(params.pop("_app", "") or self.labels.get("app") or "")
        parent_id = str(params.pop("_parent", "") or "")
        started = time.time()
        fn = self._handlers.get((capability, action))
        if fn is None:
            self._post_result(task_id, False, error={
                "code": "handler_error",
                "message": f"未注册动作 {capability}/{action}",
            }, duration_ms=0)
            self._trace_call(capability, action, 0, False,
                             f"未注册动作 {capability}/{action}")
            return
        h = None
        if harness_meta and not (capability == "db" and action in ("append", "write")):
            try:
                from .harness.runtime import start as _h_start, emit as _h_emit
                h = _h_start(harness_meta, capability, action, task_id)
                _h_emit(self.client, h)
            except Exception:  # noqa: BLE001 - 观测不能影响业务
                h = None
        try:
            try:
                from .observability.usage_context import scope as _usage_scope
                scope = _usage_scope(task_id=task_id, agent_id=self.agent_id,
                                     capability=capability, action=action,
                                     round=round_id, app=app_id)
            except Exception:  # noqa: BLE001 - 记账上下文不能拦住任务本身
                from contextlib import nullcontext
                scope = nullcontext()
            with scope:
                value = fn(params, {"agent_id": self.agent_id, "task_id": task_id,
                                    "capability": capability, "action": action,
                                    "parent_task": parent_id,
                                    "client": self.client})
            dur = int((time.time() - started) * 1000)
            if h:
                # 先写 return 事件、再回执：Coordinator 看到任务终态就立刻 closeout，
                # 反过来读会把最后一步落成 status=running / cost=0。
                try:
                    from .harness.runtime import finish as _h_finish, emit as _h_emit
                    _h_emit(self.client, _h_finish(h, True, value))
                except Exception:  # noqa: BLE001
                    pass
            self._post_result(task_id, True, result=value, duration_ms=dur)
            self._trace_call(capability, action, dur, True)
        except Exception as e:  # noqa: BLE001
            tb = traceback.format_exc(limit=3)
            self.last_error = f"{type(e).__name__}: {e}"
            dur = int((time.time() - started) * 1000)
            if h:
                try:
                    from .harness.runtime import finish as _h_finish, emit as _h_emit
                    _h_emit(self.client, _h_finish(h, False, error={
                        "code": "handler_error", "message": f"{type(e).__name__}: {e}"}))
                except Exception:  # noqa: BLE001
                    pass
            self._post_result(task_id, False, error={
                "code": "handler_error",
                "message": f"{type(e).__name__}: {e}",
                "detail": tb[-800:],
            }, duration_ms=dur)
            self._trace_call(capability, action, dur, False, f"{type(e).__name__}: {e}")

    def _trace_call(self, capability: str, action: str, duration_ms: int,
                    ok: bool, error: str = "") -> None:
        """把实际 Agent 动作交给框架可观测性；没有 trace 时是 no-op。"""
        try:
            from .observability.runtime_trace import record_agent_call
            record_agent_call(agent_id=self.agent_id, capability=capability,
                              action=action, duration_ms=duration_ms, ok=ok,
                              error=error)
        except Exception:  # noqa: BLE001 - 观测失败不影响任务结果
            pass

    def _post_result(self, task_id: str, ok: bool, result: Any = None,
                     error: Optional[Dict[str, Any]] = None,
                     duration_ms: Optional[int] = None) -> None:
        for i in range(3):
            try:
                self.client.result(task_id, self.agent_id, ok, result, error, duration_ms)
                return
            except HubError as e:
                self.last_error = str(e)
                time.sleep(0.5 * (i + 1))
