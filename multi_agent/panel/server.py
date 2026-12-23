"""面板服务：一个只读为主、写操作很少的管理端（stdlib HTTP，不引框架）。

路由表（全部 JSON，除 `/` 给 HTML）
----------------------------------
    GET  /                管理页面
    GET  /healthz         存活
    GET  /api/overview    计数 + Hub 状态 + 模式表
    GET  /api/panel       整份清单（Agent/角色/技能/知识库/模型/任务/模板/能力目录）
    GET  /api/catalog     可派能力目录（含模型、槽位、角色自我上报）
    GET  /api/orchestrations       编排记录列表
    GET  /api/orchestration/<id>   单次编排（计划/节点状态/归并结果）
    GET  /api/task-queue           任务库状态与明细（SQLite / MySQL）
    GET  /api/teams       团队模板目录（debate_stock / meeting 等 + 在线状态 + attach 命令）
    POST /api/claim       {role, agent}        认领角色
    POST /api/release     {role}               释放
    POST /api/dispatch    {role, action, params, agent, idempotency_key}  派活
    POST /api/task-queue/enqueue {role, action, params} 或 {tasks:[...]}  显式入任务库
    POST /api/task-queue/{cancel,retry,sweep}  取消 / 重试 / 立即巡检
    POST /api/orchestrate {goal, template_id, params, wait, ...}  有模板直派/无模板拆分编排
    POST /api/roles       {name, agent, actions, ...}    建角色（写 overlay）
    POST /api/reload      重载 profile
    POST /api/hub         {url, token}         接入 Hub（URL 落盘，token 只在内存）
    POST /api/teams/register {team_id}         登记团队模板并返回各 Agent 的 attach 命令
    POST /api/teams/preset {team_id, agent_id, preset, command?} 保存 Agent 接入运行时/自定义命令
    POST /api/agents/remove {agent_id, team_id?} 移除/解绑 Agent（Hub 拉黑 + 清本地记录）
    POST /api/workspace/companies/register {id,title,roles,hub_url?} 公司/部门入驻园区
    POST /api/workspace/orchestrate {goal, wait?} 公共任务入口：强思考模型选公司/部门后编排
    POST /api/workspace/agents/remove {agent_id} 从园区公共 Agent 资源移除机器
    POST /api/workspace/resources/lease {company_id, agent_id?} 公司/部门申请空闲 Agent
    POST /api/workspace/resources/release {agent_id} 员工全部释放后让 Agent 回空闲池

写操作只有四类，且都必须过 `PanelState` 里的判断（模型可派活、占用原子、
角色归属正确）。HTTP 层不做业务判断，避免两边口径不一致。
"""
from __future__ import annotations

import json
import html as html_lib
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, urlparse

from ..modes import list_modes
from .inventory import PanelState
from .server_develop import render_server_develop_html
from .ui import PANEL_HTML
from .workspace import WorkspaceState, render_company_html

MAX_BODY = 8 << 20

_PLUGIN_PAGES = [
    ("creative-workbench", "创作平台"),
    ("ai-chain", "AI 产业链跟踪"),
    ("pharma-invest", "药品投资"),
    ("ak-agents", "AK Agents"),
    ("ak-harness", "AK Harness"),
]
_PLUGIN_LABELS = dict(_PLUGIN_PAGES)
_PLUGIN_PAGE_APPS = {
    "creative-workbench": "creative_workbench",
}


def _render_plugin_page(panel: str, base_path: str, token_q: Optional[str],
                        dsh_base: str) -> str:
    """园区面板里的插件页入口：复用 DSH 现有页面/API，不复制数据库。"""
    label = _PLUGIN_LABELS.get(panel, panel)
    src = dsh_base.rstrip("/") + "/?panel=" + quote(panel)
    app = _PLUGIN_PAGE_APPS.get(panel)
    if app:
        src += "&park=1&park_app=" + quote(app)
        if token_q:
            src += "&park_token=" + quote(token_q)
    back = base_path + "/" + (("?token=" + quote(token_q)) if token_q else "")
    return (
        "<!doctype html><html lang='zh'><head><meta charset='utf-8'>"
        f"<title>{html_lib.escape(label)} · 园区面板</title>"
        "<style>html,body{margin:0;height:100%;font-family:system-ui,sans-serif;background:#f8fafc}"
        ".bar{height:42px;display:flex;align-items:center;gap:12px;padding:0 14px;"
        "background:#fff;border-bottom:1px solid #cbd5e1;font-size:13px}"
        ".bar a{color:#2563eb;text-decoration:none}.bar b{font-size:14px}"
        "iframe{display:block;width:100%;height:calc(100% - 43px);border:0}</style></head>"
        f"<body><div class='bar'><a href='{html_lib.escape(back, quote=True)}'>← 园区</a>"
        f"<b>{html_lib.escape(label)}</b>"
        f"<a href='{html_lib.escape(src, quote=True)}' target='_blank' rel='noopener'>新窗口打开</a>"
        "<span style='color:#64748b'>复用现有插件页面/接口，与插件侧共用同一份项目数据</span></div>"
        f"<iframe src='{html_lib.escape(src, quote=True)}' title='{html_lib.escape(label, quote=True)}'"
        " allow='clipboard-read; clipboard-write; fullscreen'></iframe>"
        f"<div id='akAssign' style='position:fixed;top:52px;right:14px;display:none;"
        "background:#ecfdf5;border:1px solid #10b981;color:#065f46;padding:8px 12px;"
        "border-radius:8px;font:13px system-ui;z-index:9999'></div>"
        "<script>(function(){"
        f"var base={json.dumps(base_path)};var token={json.dumps(token_q or '')};"
        "window.addEventListener('message',function(ev){"
        "if(ev.origin!==window.location.origin)return;"
        "var d=ev.data||{};if(d.type!=='ak-agent-assigned')return;"
        "var box=document.getElementById('akAssign');"
        "var a=document.createElement('a');"
        "a.href=base+'/?app='+encodeURIComponent(d.app||'')"
        "+(token?'&token='+encodeURIComponent(token):'')"
        "+(d.runId?'#'+encodeURIComponent(d.runId):'');"
        "a.textContent='任务已派发给园区 Agent，查看任务进度';a.target='_blank';"
        "a.style.color='#065f46';box.textContent='';box.appendChild(a);"
        "box.style.display='block';});})();</script></body></html>"
    )




class PanelServer:
    def __init__(self, profile_path: Optional[str] = None, host: str = "127.0.0.1", port: int = 8899,
                 state_path: Optional[str] = None, overlay: Optional[str] = None,
                 token: Optional[str] = None, workspace: Optional[str] = None,
                 require_token: Optional[bool] = None):
        self.workspace: Optional[WorkspaceState] = None
        self._workers_running = False
        if workspace:
            self.workspace = WorkspaceState(workspace)
            self.state = self.workspace.apps[self.workspace.default_app_id()]
        else:
            if not profile_path:
                raise ValueError("PanelServer 需要 profile_path 或 workspace")
            self.state = PanelState(profile_path, state_path=state_path, overlay=overlay)
        self.token, self.require_token = _resolve_panel_token(
            token, require_token, profile_path=profile_path, workspace=workspace)
        loopback = str(host) in ("127.0.0.1", "::1", "localhost")
        if not self.token:
            # 无 token 鉴权是显式本机调试选项：必须给出明确警告，非回环绑定直接拒绝。
            print(f"[panel] 警告：未启用 token 鉴权（--no-token），绑定 {host}:{port}；"
                  "任意本机/网络客户端都可访问面板 API 与本地文件读取入口。",
                  file=sys.stderr)
            if not loopback and os.environ.get(
                    "MULTI_AGENT_PANEL_ALLOW_INSECURE_BIND", "").strip() != "1":
                raise ValueError(
                    f"拒绝在非回环地址 {host}:{port} 上以无 token 模式启动面板；"
                    "请启用 token，或显式设置 MULTI_AGENT_PANEL_ALLOW_INSECURE_BIND=1")
        if self.workspace is not None:
            self.workspace.set_app_installed_hook(self._on_app_installed)
        base_path = os.environ.get("MULTI_AGENT_PANEL_BASE", "").strip()
        if base_path and not base_path.startswith("/"):
            base_path = "/" + base_path
        self.base_path = base_path.rstrip("/")
        self.cors_origins: List[str] = [x.strip() for x in
                                        os.environ.get("MULTI_AGENT_PANEL_CORS", "").split(",")
                                        if x.strip()]
        # 传 callable：每次渲染页面/重载都按当前 profile 动态计算，而不是启动时定死。
        handler = _make_handler(self.state, self.token, self.workspace,
                                self.base_path, cors_origins=self.cors_origins,
                                wait_js_allowed=self._wait_js_allowed)
        self._httpd = ThreadingHTTPServer((host, port), handler)
        self._httpd.daemon_threads = True
        self.host = host
        self.port = self._httpd.server_address[1]
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}"

    @property
    def url_with_token(self) -> str:
        """面板实际可打开的地址：开了鉴权就把 token 带上，省得人去翻文件。"""
        if not self.token:
            return self.url + "/"
        return self.url + "/?token=" + quote(self.token, safe="")

    def _wait_js_allowed(self, st: Optional[PanelState] = None) -> bool:
        """按当前选中应用（workspace 下 ?app= 对应状态）取 wait.js 开关。"""
        target = st if st is not None else self.state
        getter = getattr(target, "ui_wait_js_allowed", None)
        return bool(getter()) if callable(getter) else False

    def serve_forever(self) -> None:
        self._start_workers()
        print(f"[panel] {self.url_with_token}")
        self._httpd.serve_forever()

    def start_background(self) -> threading.Thread:
        self._start_workers()
        print(f"[panel] {self.url_with_token}")
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="panel-http", daemon=True)
        self._thread.start()
        return self._thread

    def _worker_states(self):
        if self.workspace is not None:
            return list(self.workspace.apps.values())
        return [self.state]

    def _on_app_installed(self, st: PanelState) -> None:
        """workspace 动态登记新公司/部门时，如果服务已启动就给它起队列 worker。"""
        if self._workers_running:
            st.start_queue_worker()

    def _start_workers(self) -> None:
        self._workers_running = True
        for st in self._worker_states():
            st.start_queue_worker()

    def _stop_workers(self) -> None:
        self._workers_running = False
        for st in self._worker_states():
            st.stop_queue_worker()

    def stop(self) -> None:
        self._stop_workers()
        self._httpd.shutdown()
        self._httpd.server_close()


def _read_existing_token(token_path: Path) -> str:
    try:
        return token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _persist_token_atomic(token_path: Path, value: str) -> str:
    """原子写 token 文件（0600）；已有非空值则返回已有值，空/不可读文件会被覆盖。"""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_name(
        token_path.name + f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        try:
            os.write(fd, (value + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(str(tmp), 0o600)
        except OSError:
            pass
        try:
            os.link(str(tmp), str(token_path))
            return value
        except FileExistsError:
            existing = _read_existing_token(token_path)
            if existing:
                return existing
            # 文件存在但为空/不可读：原子替换成刚写入的 token。
            os.replace(str(tmp), str(token_path))
            try:
                os.chmod(str(token_path), 0o600)
            except OSError:
                pass
            return value
    finally:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass


def _resolve_panel_token(token: Optional[str], require_token: Optional[bool],
                         profile_path: Optional[str] = None,
                         workspace: Optional[str] = None) -> tuple[Optional[str], bool]:
    """面板鉴权 token：显式传入 > 环境变量 > 落盘文件（没有就生成）。

    默认必须带 token（issue #207：无 token 时任意网页都能把面板当本地文件读取入口）。
    ``MULTI_AGENT_PANEL_NO_TOKEN=1`` 或构造时传 ``require_token=False`` 可显式关掉，
    仅供本机调试。token 不写进 profile YAML（会丢注释、进版本库），落在 profile 旁的
    ``<profile>.panel_token``（0600）或 ``$MULTI_AGENT_PANEL_TOKEN_FILE``。
    """
    if require_token is None:
        flag = os.environ.get("MULTI_AGENT_PANEL_NO_TOKEN", "").strip().lower()
        require_token = flag not in ("1", "true", "yes", "on")
    if not require_token:
        return (token or None), False
    if token:
        return token, True
    env = os.environ.get("MULTI_AGENT_PANEL_TOKEN", "").strip()
    if env:
        return env, True
    file_hint = os.environ.get("MULTI_AGENT_PANEL_TOKEN_FILE", "").strip()
    if file_hint:
        token_path = Path(file_hint).expanduser()
    elif profile_path:
        token_path = Path(profile_path).expanduser().with_suffix(
            Path(profile_path).suffix + ".panel_token")
    elif workspace:
        ws = Path(workspace).expanduser()
        if ws.is_dir():
            token_path = ws / ".panel_token"
        else:
            token_path = ws.with_suffix(ws.suffix + ".panel_token")
    else:
        return secrets.token_urlsafe(24), True
    existing = _read_existing_token(token_path)
    if existing:
        return existing, True
    value = secrets.token_urlsafe(24)
    try:
        persisted = _persist_token_atomic(token_path, value)
        return persisted, True
    except OSError:
        # 落不了盘也不退化成无鉴权：仍使用进程内 token，并在日志里明确提示。
        print(f"[panel] 警告：无法写入 token 文件 {token_path}，本次使用进程内临时 token，"
              "重启后会变化。", file=sys.stderr)
        return value, True

def _cors_allowed(origin: str, host: str, extra: Optional[List[str]] = None) -> bool:
    """跨域放行判定：同源（Origin 与 Host 一致）或显式白名单。"""
    if not origin:
        return False
    if origin in (extra or []):
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    return bool(parsed.netloc) and parsed.netloc.lower() == (host or "").lower()


def _make_handler(state: PanelState, token: Optional[str],
                  workspace: Optional[WorkspaceState] = None,
                  base_path: str = "",
                  cors_origins: Optional[List[str]] = None,
                  wait_js_allowed: Any = False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MultiAgentPanel/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        # ---------- 基础 ----------
        def _authorized(self) -> bool:
            if not token:
                return True
            supplied = self.headers.get("X-Panel-Token") or ""
            if not supplied:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    supplied = auth[7:]
            if not supplied:
                supplied = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
            return supplied == token

        def _cors(self) -> None:
            # 跨域默认不放行：只有同源或显式白名单（MULTI_AGENT_PANEL_CORS）才回 CORS 头。
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return
            if not _cors_allowed(origin, self.headers.get("Host") or "", cors_origins):
                return
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-Panel-Token, Authorization")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send(self, status: int, payload: Any = None) -> None:
            body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self._cors()
            self.send_header("Cache-Control", "no-store")
            if payload is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _html(self, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _download(self, path: Path, filename: str) -> None:
            size = path.stat().st_size
            safe_name = Path(filename).name.replace('"', "").replace("\r", "").replace("\n", "")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition",
                             f'attachment; filename="{safe_name}"')
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with path.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile)

        def _error(self, status: int, code: str, message: str) -> None:
            self._send(status, {"ok": False, "code": code, "error": message})

        def _body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("请求体应为 JSON 对象")
            return data

        def _app_state(self, parsed) -> PanelState:
            """workspace 模式下按 ?app=<id> 选应用；单应用模式固定返回 state。"""
            if workspace is None:
                return state
            q = parse_qs(parsed.query)
            app_id = (q.get("app") or [""])[0].strip() or workspace.default_app_id()
            st = workspace.app(app_id)
            if st is None:
                raise KeyError(f"没有这个应用：{app_id!r}")
            return st

        def _team_profile_paths(self):
            if workspace is None:
                return None
            try:
                return [str(a.profile_path) for a in workspace.workspace.apps]
            except AttributeError:
                return None

        # ---------- 路由 ----------
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if base_path and (path == base_path or path.startswith(base_path + "/")):
                suffix = path[len(base_path):] or "/"
                self.path = suffix + (("?" + parsed.query) if parsed.query else "")
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
            if path.startswith("/api/orchestration/"):
                if not self._authorized():
                    return self._error(401, "unauthorized", "需要 X-Panel-Token")
                try:
                    st = self._app_state(parsed)
                    parts = path.strip("/").split("/")
                    if len(parts) == 4 and parts[2] and parts[3] in ("report", "artifact", "log"):
                        run_id, action = parts[2], parts[3]
                        if action == "report":
                            run = st.get_orchestration(run_id)
                            if run is None:
                                return self._error(404, "run_missing",
                                                   f"没有这次编排：{run_id!r}")
                            output = str(run.get("output") or "")
                            if not output.strip():
                                return self._error(404, "output_missing",
                                                   "这次编排还没有可下载的输出")
                            data = output.encode("utf-8")
                            self.send_response(200)
                            self._cors()
                            self.send_header("Content-Type", "text/markdown; charset=utf-8")
                            self.send_header("Content-Disposition",
                                             f'attachment; filename="report-{run_id}.md"')
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            return self.wfile.write(data)
                        if action == "log":
                            text = st.orchestration_log(run_id)
                            if text is None:
                                return self._error(404, "run_missing",
                                                   f"没有这次编排：{run_id!r}")
                            data = text.encode("utf-8")
                            self.send_response(200)
                            self._cors()
                            self.send_header("Content-Type", "text/markdown; charset=utf-8")
                            self.send_header("Content-Disposition",
                                             f'attachment; filename="execution-log-{run_id}.md"')
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            return self.wfile.write(data)
                        q = parse_qs(parsed.query)
                        art = st.orchestration_artifact_path(
                            run_id, (q.get("index") or [""])[0])
                        if art is None:
                            return self._error(404, "artifact_missing",
                                               "没有这个产出文件")
                        data = art.read_bytes()
                        mime = mimetypes.guess_type(str(art))[0] or "application/octet-stream"
                        safe_name = art.name.replace('"', "").replace("\r", "").replace("\n", "")
                        ascii_name = (safe_name.encode("ascii", "ignore").decode()
                                      or f"artifact-{q.get('index', ['0'])[0]}{art.suffix}")
                        self.send_response(200)
                        self._cors()
                        self.send_header("Content-Type", mime)
                        self.send_header("Content-Disposition",
                                         f"attachment; filename=\"{ascii_name}\"; "
                                         f"filename*=UTF-8''{quote(safe_name)}")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        return self.wfile.write(data)
                except KeyError as e:
                    return self._error(404, "app_missing", str(e))
                except Exception as e:
                    return self._error(500, "server_error", f"{type(e).__name__}: {e}")
            if path == "/plugin":
                if not self._authorized():
                    return self._error(401, "unauthorized", "需要 X-Panel-Token")
                q = parse_qs(parsed.query)
                panel = (q.get("panel") or [""])[0].strip()
                if not re.fullmatch(r"[A-Za-z0-9._-]+", panel or ""):
                    return self._error(400, "bad_request", "panel 参数不合法")
                token_q = (q.get("token") or [None])[0]
                xfh = (self.headers.get("x-forwarded-host") or "").split(",")[0].strip()
                dsh_base = ("//" + xfh) if xfh else "http://127.0.0.1:3080"
                return self._html(_render_plugin_page(
                    panel, base_path, token_q, dsh_base))
            if path in ("/", "/index.html"):
                if workspace is not None:
                    q = parse_qs(parsed.query)
                    if not (q.get("app") or [""])[0].strip():
                        if not self._authorized():
                            return self._error(401, "unauthorized", "需要 X-Panel-Token")
                        try:
                            token_q = (parse_qs(parsed.query).get("token") or [None])[0]
                            html = render_company_html(
                                workspace.snapshot(), token=token_q,
                                base_path=base_path)
                            qs = ("?token=" + quote(str(token_q))) if token_q else ""
                            url = json.dumps(f"{base_path}/api/diagnostics{qs}")
                            token_suffix = ("&token=" + quote(str(token_q))) if token_q else ""
                            plugin_links = [
                                {"name": label,
                                 "href": (f"{base_path}/plugin?panel={quote(pid)}"
                                          + token_suffix)}
                                for pid, label in _PLUGIN_PAGES
                            ]
                            banner = (
                                "<script>(function(){"
                                "var box=document.createElement('div');"
                                "box.id='parkDataInterface';"
                                "box.style.cssText='margin:8px 14px;padding:9px 12px;"
                                "border:1px solid #94a3b8;border-radius:8px;background:#fff;"
                                "font:13px sans-serif';"
                                "box.textContent='数据接口检查中…';"
                                "document.body.insertBefore(box,document.body.firstChild);"
                                f"var apps={json.dumps(plugin_links, ensure_ascii=False)};"
                                "var nav=document.createElement('div');"
                                "nav.style.cssText='display:flex;flex-wrap:wrap;gap:8px;"
                                "margin:8px 14px 0;font:13px sans-serif';"
                                "apps.forEach(function(a){"
                                "var x=document.createElement('a');"
                                "x.href=a.href;x.textContent=a.name;"
                                "x.style.cssText='border:1px solid #cbd5e1;border-radius:999px;"
                                "padding:5px 10px;background:#fff;color:#2563eb;"
                                "text-decoration:none';nav.appendChild(x);});"
                                "document.body.insertBefore(nav,document.body.firstChild);"
                                f"fetch({url}).then(function(r){{return r.json()}}).then(function(d){{"
                                "box.style.borderColor=d.ok?'#16a34a':'#dc2626';"
                                "box.textContent=(d.ok?'✓ 数据接口已接入':'✗ 数据接口未接入')"
                                "+' · '+(d.items||[]).map(function(x){"
                                "return (x.ok?'✓':'✗')+x.name}).join(' · ');"
                                "}).catch(function(e){"
                                "box.style.borderColor='#dc2626';"
                                "box.textContent='✗ 数据接口未接入：'+e;});"
                                "})()</script>"
                            )
                            if "</body>" in html:
                                html = html.replace("</body>", banner + "</body>", 1)
                            return self._html(html)
                        except Exception as e:
                            return self._error(500, "server_error",
                                               f"{type(e).__name__}: {e}")
                if callable(wait_js_allowed):
                    try:
                        selected_state = self._app_state(parsed)
                    except KeyError as e:
                        return self._error(404, "app_missing", str(e))
                    allowed = bool(wait_js_allowed(selected_state))
                else:
                    allowed = bool(wait_js_allowed)
                page = PANEL_HTML.replace("__PANEL_BASE__", base_path)
                page = page.replace("__WAIT_JS_ALLOWED__",
                                    "true" if allowed else "false")
                return self._html(page)
            if path == "/healthz":
                return self._send(200, {"ok": True})
            if not self._authorized():
                return self._error(401, "unauthorized", "需要 X-Panel-Token")
            try:
                if path == "/server-develop":
                    if workspace is None or not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    manager = workspace.server_develop_manager()
                    token_q = (parse_qs(parsed.query).get("token") or [None])[0] or token
                    return self._html(render_server_develop_html(
                        config=manager.config_snapshot(), token=token_q,
                        base_path=base_path, title=str(manager.title or "Server Develop")))
                if workspace is not None and path == "/api/server-develop/runs":
                    if not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    manager = workspace.server_develop_manager()
                    q = parse_qs(parsed.query)
                    limit = int((q.get("limit") or ["30"])[0] or 30)
                    return self._send(200, {"ok": True,
                                            "runs": manager.summaries(limit)})
                if (workspace is not None
                        and path.startswith("/api/server-develop/download/")):
                    if not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    run_id = path.split("/api/server-develop/download/", 1)[1].strip()
                    manager = workspace.server_develop_manager()
                    run = manager.run(run_id)
                    if run is None:
                        return self._error(404, "run_missing",
                                           f"没有这次运行：{run_id!r}")
                    archive = str((run.get("release") or {}).get("archive") or "")
                    if not archive or not Path(archive).is_file():
                        return self._error(404, "archive_missing",
                                           "这次运行还没有可下载的压缩包")
                    resolved = Path(archive).resolve()
                    root = manager.work_root.resolve()
                    if resolved != root and root not in resolved.parents:
                        return self._error(403, "forbidden", "压缩包不在运行目录内")
                    return self._download(resolved, resolved.name)
                if (workspace is not None
                        and path.startswith("/api/server-develop/run/")):
                    if not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    run_id = path.split("/api/server-develop/run/", 1)[1].strip()
                    run = workspace.server_develop_manager().run(run_id)
                    if run is None:
                        return self._error(404, "run_missing",
                                           f"没有这次运行：{run_id!r}")
                    return self._send(200, {"ok": True, "run": run})
                st = self._app_state(parsed)
                if path == "/api/workspace" and workspace is not None:
                    return self._send(200, {"ok": True, **workspace.snapshot()})
                if path == "/api/panel":
                    return self._send(200, {"ok": True, **st.snapshot()})
                if path.startswith("/api/task/"):
                    task_id = path.split("/api/task/", 1)[1].strip()
                    res = st.task_graph(task_id)
                    return self._send(200 if res.get("ok") else 404, res)
                if path == "/api/catalog":
                    cat = st.catalog()
                    from .orchestrate import dispatchable_catalog
                    return self._send(200, {"ok": True, "catalog": cat,
                                            "dispatchable_actions": dispatchable_catalog(cat)})
                if path == "/api/diagnostics":
                    return self._send(200, st.data_interface())
                if path == "/api/orchestrations":
                    snap = st.snapshot()
                    return self._send(200, {"ok": True,
                                            "orchestrations": snap.get("orchestrations") or []})
                if path.startswith("/api/orchestration/"):
                    run_id = path.split("/api/orchestration/", 1)[1].strip()
                    res = st.orchestration(run_id)
                    return self._send(200 if res.get("ok") else 404, res)
                if path == "/api/teams":
                    teams = st.teams(self._team_profile_paths())
                    hub_url = str(getattr(st.hub, "url", "") or "")
                    return self._send(200, {
                        "ok": True, "teams": teams,
                        "hub": {"url": hub_url, "configured": bool(hub_url),
                                "token_set": bool(getattr(st.hub, "token", "")),
                                "online": bool(teams) and any(
                                    t.get("online_agents") for t in teams)},
                    })
                if path == "/api/overview":
                    snap = st.snapshot()
                    return self._send(200, {"ok": True, "profile": snap["profile"],
                                            "counts": snap["counts"], "hub": snap["hub"],
                                            "modes": list_modes()})
                if path == "/api/task-queue/task":
                    q = parse_qs(parsed.query)
                    task_id = (q.get("id") or q.get("task_id") or [""])[0]
                    res = st.queue_task_detail(task_id)
                    return self._send(200 if res.get("ok") else 404, res)
                if path == "/api/task-queue":
                    q = parse_qs(parsed.query)
                    limit = int((q.get("limit") or ["200"])[0])
                    status = (q.get("status") or [""])[0].strip() or None
                    kind = (q.get("kind") or [""])[0].strip() or None
                    return self._send(200, {"ok": True,
                                            **st.task_queue_snapshot(
                                                limit=limit, status=status,
                                                kind=kind)})
                if path == "/api/tasks":
                    q = parse_qs(parsed.query)
                    limit = int((q.get("limit") or ["100"])[0])
                    return self._send(200, {"ok": True,
                                            "tasks": st.snapshot()["tasks"][-limit:]})
            except Exception as e:
                return self._error(500, "server_error", f"{type(e).__name__}: {e}")
            return self._error(404, "not_found", f"没有这个路径：{path}")

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if base_path and (path == base_path or path.startswith(base_path + "/")):
                suffix = path[len(base_path):] or "/"
                self.path = suffix + (("?" + parsed.query) if parsed.query else "")
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
            if not self._authorized():
                return self._error(401, "unauthorized", "需要 X-Panel-Token")
            try:
                body = self._body()
            except (ValueError, UnicodeDecodeError) as e:
                return self._error(400, "bad_request", str(e))
            try:
                if workspace is not None and path in (
                        "/api/companies/register", "/api/workspace/companies/register",
                        "/api/parks/register", "/api/workspace/parks/register"):
                    res = workspace.register_company(body)
                    status = 200 if res.get("ok") else (
                        409 if res.get("code") == "company_exists" else 400)
                    return self._send(status, res)
                if workspace is not None and path == "/api/workspace/orchestrate":
                    wait = body.get("wait", False)
                    if isinstance(wait, str):
                        wait = wait.lower() not in ("0", "false", "no")
                    res = workspace.orchestrate_global(
                        str(body.get("goal") or ""),
                        body.get("params") if isinstance(body.get("params"), dict) else {},
                        wait=bool(wait),
                        poll_interval=float(body.get("poll_interval") or 0.15),
                        timeout_s=float(body.get("timeout_s") or 300.0),
                        idempotency_key=str(body.get("idempotency_key") or ""))
                    status = 200 if res.get("ok") else (
                        409 if res.get("code") in ("route_unavailable", "no_capability",
                                                   "plan_invalid", "agent_offline",
                                                   "state_persist_failed") else 400)
                    return self._send(status, res)
                if workspace is not None and path == "/api/workspace/agents/remove":
                    res = workspace.remove_agent(str(body.get("agent_id") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if workspace is not None and path == "/api/workspace/resources/lease":
                    res = workspace.lease_resource(
                        str(body.get("company_id") or ""),
                        str(body.get("agent_id") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if workspace is not None and path == "/api/workspace/resources/release":
                    res = workspace.release_resource(
                        str(body.get("agent_id") or ""),
                        str(body.get("company_id") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if workspace is not None and path == "/api/server-develop/start":
                    if not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    res = workspace.server_develop_manager().start(
                        str(body.get("requirement") or ""),
                        repo_root=str(body.get("repo_root") or ""),
                        max_rounds=body.get("max_rounds"),
                        demo=bool(body.get("demo")),
                        accept_missing=bool(body.get("accept_missing")))
                    return self._send(200 if res.get("ok") else 409, res)
                if workspace is not None and path == "/api/server-develop/preflight":
                    if not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    res = workspace.server_develop_manager().preflight(
                        str(body.get("requirement") or ""),
                        str(body.get("repo_root") or ""))
                    return self._send(400 if res.get("error") else 200, res)
                if workspace is not None and path == "/api/server-develop/install":
                    if not workspace.server_develop_enabled:
                        return self._error(404, "not_found", "Server Develop 未启用")
                    res = workspace.server_develop_manager().install(
                        body.get("tool_ids") or [],
                        str(body.get("requirement") or ""),
                        str(body.get("repo_root") or ""))
                    return self._send(200 if "preflight" in res else 400, res)
                st = self._app_state(parsed)
                if path == "/api/assign":
                    res = st.assign_agent(str(body.get("goal") or ""),
                                          str(body.get("preset") or ""),
                                          str(body.get("cwd") or ""),
                                          images=body.get("images"))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/claim":
                    res = st.claim(str(body.get("role") or ""),
                                   str(body.get("agent") or ""),
                                   str(body.get("owner") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/release":
                    return self._send(200, st.release(str(body.get("role") or "")))
                if path == "/api/dispatch":
                    queue_flag = body.get("queue", body.get("queued"))
                    if queue_flag is None and st.queue is not None:
                        queue_flag = True
                    if isinstance(queue_flag, str):
                        queue_flag = queue_flag.strip().lower() not in (
                            "", "0", "false", "no")
                    if queue_flag:
                        res = st.enqueue_task({
                            "role": str(body.get("role") or ""),
                            "action": str(body.get("action") or ""),
                            "params": body.get("params") or {},
                            "agent": str(body.get("agent") or ""),
                            "model_kind": str(body.get("model_kind") or ""),
                            "idempotency_key": str(body.get("idempotency_key") or ""),
                            "source": "panel",
                        })
                    else:
                        res = st.dispatch(str(body.get("role") or ""),
                                          str(body.get("action") or ""),
                                          body.get("params") or {},
                                          str(body.get("agent") or ""),
                                          str(body.get("model_kind") or ""),
                                          str(body.get("idempotency_key") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path in ("/api/task-queue", "/api/task-queue/enqueue"):
                    tasks = body.get("tasks")
                    if isinstance(tasks, list):
                        results = [st.enqueue_task(dict(t))
                                   for t in tasks if isinstance(t, dict)]
                        ok = bool(results) and all(r.get("ok") for r in results)
                        return self._send(200 if ok else 409,
                                          {"ok": ok, "results": results,
                                           "enqueued": sum(
                                               1 for r in results if r.get("ok"))})
                    res = st.enqueue_task(body)
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/ui":
                    res = st.enqueue_ui_task(body)
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/ui/claim":
                    res = st.claim_ui_queue_task(str(body.get("id") or ""),
                                                 str(body.get("client") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/ui/complete":
                    ok = body.get("ok")
                    if isinstance(ok, str):
                        ok = ok.lower() not in ("", "0", "false", "no")
                    res = st.complete_ui_queue_task(
                        str(body.get("id") or ""), bool(ok),
                        result=body.get("result"),
                        error=str(body.get("error") or ""),
                        client=str(body.get("client") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/ui/heartbeat":
                    res = st.heartbeat_ui_queue_task(
                        str(body.get("id") or ""),
                        str(body.get("client") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/retry":
                    res = st.retry_queue_task(str(body.get("id") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/cancel":
                    res = st.cancel_queue_task(str(body.get("id") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/task-queue/sweep":
                    res = st.run_queue_sweep()
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/orchestrate":
                    wait = body.get("wait", True)
                    if isinstance(wait, str):
                        wait = wait.lower() not in ("0", "false", "no")
                    res = st.orchestrate(
                        str(body.get("goal") or ""),
                        body.get("params") if isinstance(body.get("params"), dict) else {},
                        str(body.get("template_id") or ""),
                        wait=bool(wait),
                        poll_interval=float(body.get("poll_interval") or 0.15),
                        timeout_s=float(body.get("timeout_s") or 300.0),
                        idempotency_key=str(body.get("idempotency_key") or ""))
                    status = 200 if res.get("ok") else (
                        409 if res.get("code") in ("plan_invalid", "no_capability",
                                                   "agent_offline", "template_missing",
                                                   "state_persist_failed") else 400)
                    return self._send(status, res)
                if path == "/api/roles":
                    res = st.create_role(body)
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/reload":
                    res = st.reload()
                    if isinstance(res, dict):
                        res = dict(res)
                        res["wait_js_allowed"] = st.ui_wait_js_allowed()
                    return self._send(200, res)
                if path == "/api/agents/remove":
                    res = st.remove_agent(str(body.get("agent_id") or ""),
                                          str(body.get("team_id") or ""))
                    return self._send(200 if res.get("ok") else 409, res)
                if path == "/api/hub":
                    res = st.connect_hub(str(body.get("url") or ""),
                                         str(body.get("token") or ""))
                    status = 200 if res.get("ok") else (
                        409 if res.get("code") == "state_persist_failed" else 400)
                    return self._send(status, res)
                if path == "/api/teams/register":
                    res = st.register_team(
                        str(body.get("team_id") or body.get("id") or ""),
                        self._team_profile_paths())
                    status = 200 if res.get("ok") else (
                        409 if res.get("code") == "state_persist_failed" else 404)
                    return self._send(status, res)
                if path == "/api/teams/preset":
                    res = st.set_agent_attach(
                        str(body.get("team_id") or body.get("id") or ""),
                        str(body.get("agent_id") or body.get("agent") or ""),
                        preset=str(body.get("preset") or ""),
                        command=(body.get("command") if body.get("command") is not None
                                 else None),
                        profile_paths=self._team_profile_paths())
                    status = 200 if res.get("ok") else (
                        409 if res.get("code") == "state_persist_failed" else
                        (404 if res.get("code") in ("team_missing", "agent_missing")
                         else 400))
                    return self._send(status, res)
            except Exception as e:
                return self._error(500, "server_error", f"{type(e).__name__}: {e}")
            return self._error(404, "not_found", f"没有这个路径：{path}")

    return Handler
