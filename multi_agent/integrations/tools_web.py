"""互联网 / 前端开发的动作集：起本地服务、真访问页面、截图、抓控制台错误。

`dev_tools` 解决「代码写得对不对」（只读），`runner` 解决「脚本能不能跑」；本模块补的
是第三条：**页面跑起来对不对**。三者的边界不重叠。

    check       环境自检：python / playwright / chromium 各自可用否（缺就明说）
    serve       起本地静态服务（只允许 python -m http.server），返回 pid/port/url
    probe       HTTP 取状态码/标题/字节数/外链；with_js=true 时用浏览器取 console 错误
    screenshot  Playwright 截图到 png，写完校验非空
    stop        停掉本实例起的服务（进程组 kill，不留孤儿）
    list        列出本实例起的服务

三条硬边界，与 runner 一致：

1. **路径不出白名单**：cwd / 输出文件先 realpath 再判前缀，沿用 `AGENT_RUN_ALLOW`；
2. **默认只打本机**：127.0.0.1 / localhost / ::1。要访问公网必须显式 `allow_public=true`，
   并在返回值里标明——不是偷偷放开；
3. **缺能力不假成功**：没有 chromium 就返回 `missing`，绝不交一张空白图充数。

`serve` 只允许跑 Python 的静态服务模块，不接受任意命令；想跑 dev server 请用
`runner/py`（那里有脚本白名单）。
"""
from __future__ import annotations

import html.parser
import ipaddress
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

try:  # 包内运行
    from .runner import (ALLOW_ENV, DEFAULT_TIMEOUT, MAX_OUTPUT_BYTES, Denied,
                         _is_allowed, _tail)
except ImportError:  # 直接运行
    from runner import (ALLOW_ENV, DEFAULT_TIMEOUT, MAX_OUTPUT_BYTES,  # type: ignore
                        Denied, _is_allowed, _tail)

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
_PNG_MAX_BYTES = 20 * 1024 * 1024


# --------------------------------------------------------------------------- 状态
class _State:
    """本进程起过的服务与 chromium 可用性缓存（线程安全）。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.servers: Dict[int, Dict[str, Any]] = {}
        self._browser_probe: Optional[Dict[str, Any]] = None

    def add(self, rec: Dict[str, Any]) -> None:
        with self.lock:
            self.servers[int(rec["pid"])] = rec

    def drop(self, pid: int) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self.servers.pop(int(pid), None)

    def all(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(v) for v in self.servers.values()]

    def browser_probe(self) -> Optional[Dict[str, Any]]:
        with self.lock:
            return dict(self._browser_probe) if self._browser_probe else None

    def set_browser_probe(self, value: Dict[str, Any]) -> None:
        with self.lock:
            self._browser_probe = value


_STATE = _State()


# --------------------------------------------------------------------- 环境自检
def check(probe_browser: bool = True) -> Dict[str, Any]:
    """探测本机能不能跑前端验证。缺什么就写什么，不猜。"""
    out: Dict[str, Any] = {"ok": True, "available": [], "missing": []}

    out["python"] = sys.executable
    out["available"].append("python")

    playwright_ok = False
    try:
        import playwright  # noqa: F401
        playwright_ok = True
        out["available"].append("playwright")
    except Exception as exc:  # noqa: BLE001
        out["missing"].append("playwright")
        out["playwright_error"] = f"{type(exc).__name__}: {exc}"

    if not playwright_ok:
        out["chromium"] = False
        out["missing"].append("chromium")
        out["hint"] = "pip install playwright && playwright install chromium"
        out["ok"] = False
        return out

    cached = _STATE.browser_probe()
    if cached is None and probe_browser:
        cached = _launch_once()
        _STATE.set_browser_probe(cached)
    if cached and cached.get("ok"):
        out["chromium"] = True
        out["available"].append("chromium")
        out["browser_version"] = cached.get("version", "")
    else:
        out["chromium"] = False
        out["missing"].append("chromium")
        if cached:
            out["chromium_error"] = cached.get("error", "")
        out["hint"] = "playwright install chromium（缺浏览器二进制时）"
        out["ok"] = False
    return out


def _launch_once() -> Dict[str, Any]:
    """真实启动一次 chromium——能启动才算有，不看包有没有装。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox"])
            version = browser.version
            browser.close()
        return {"ok": True, "version": version}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}


# -------------------------------------------------------------------- 路径白名单
def _resolve_dir(path: str) -> Path:
    root = Path(str(path or ".")).resolve()
    if not _is_allowed(root):
        raise Denied(f"目录不在白名单内：{root}（{ALLOW_ENV}=须含该目录）")
    if not root.is_dir():
        raise Denied(f"目录不存在：{root}")
    return root


def _resolve_out(path: str, must_end: str = "") -> Path:
    target = Path(str(path or "")).resolve()
    if not str(path or "").strip():
        raise Denied("缺少输出路径")
    if not _is_allowed(target):
        raise Denied(f"输出路径不在白名单内：{target}")
    if must_end and not str(target).lower().endswith(must_end):
        raise Denied(f"输出文件后缀必须是 {must_end}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_listen(host: str, port: int, timeout_s: float = 8.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


# ------------------------------------------------------------------------- serve
def serve(root: str = ".", port: int = 0, host: str = "127.0.0.1",
          wait_s: float = 8.0) -> Dict[str, Any]:
    """起一个静态服务（只跑 python -m http.server，不跑任意命令）。"""
    workdir = _resolve_dir(root)
    if host not in _LOCAL_HOSTS:
        raise Denied(f"serve 只允许本机地址：{host}")
    actual_port = int(port) if int(port) > 0 else _free_port()

    cmd = [sys.executable, "-m", "http.server", str(actual_port),
           "--bind", host, "--directory", str(workdir)]
    proc = subprocess.Popen(  # noqa: S603 - 参数固定，shell=False
        cmd, cwd=str(workdir), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True)
    if not _wait_listen(host, actual_port, wait_s):
        _kill(proc.pid)
        err = ""
        try:
            _, err_b = proc.communicate(timeout=3)
            err = err_b.decode("utf-8", "replace")[:400]
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": "serve_not_listening", "port": actual_port,
                "root": str(workdir), "stderr": err}

    rec = {"pid": proc.pid, "port": actual_port, "host": host,
           "root": str(workdir), "url": f"http://{host}:{actual_port}/",
           "started": time.time()}
    _STATE.add(rec)
    return {"ok": True, **rec}


def _kill(pid: int) -> Dict[str, Any]:
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        return {"killed": False, "reason": "already_gone"}
    except OSError as exc:
        return {"killed": False, "reason": f"{type(exc).__name__}: {exc}"}
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except OSError:
            return {"killed": True}
        time.sleep(0.1)
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
        return {"killed": True, "forced": True}
    except OSError:
        return {"killed": True, "forced": True, "note": "signal delivered, pid gone"}


def stop(pid: int) -> Dict[str, Any]:
    rec = _STATE.drop(int(pid))
    result = _kill(int(pid))
    return {"ok": True, "pid": int(pid), **result,
            "known": bool(rec), "url": (rec or {}).get("url")}


def list_servers() -> Dict[str, Any]:
    recs = _STATE.all()
    alive = []
    for rec in recs:
        try:
            os.kill(int(rec["pid"]), 0)
            alive.append(rec)
        except OSError:
            _STATE.drop(int(rec["pid"]))
    return {"count": len(alive), "servers": alive}


# ------------------------------------------------------------------------- probe
class _PageScan(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._in_title = False
        self.anchors = 0
        self.scripts = 0
        self.images = 0
        self.links: List[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag == "title":
            self._in_title = True
        elif tag == "a":
            self.anchors += 1
            href = dict(attrs).get("href")
            if href and len(self.links) < 50:  # 文档承诺「内链外链」，给可核对的清单
                self.links.append(str(href)[:300])
        elif tag == "script":
            self.scripts += 1
        elif tag == "img":
            self.images += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data.strip()


def _public_ip(host: str) -> None:
    """解析 host 的每个地址，任何一个不是公网地址就拒。

    只查 hostname 字符串挡不住 `169.254.169.254`、`10.0.0.0/8`、以及解析到内网的
    域名；而 `allow_public=true` 的语义是「可以出网」，不是「什么都能打」。
    """
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise Denied(f"域名解析失败，无法确认是公网地址：{host}（{exc}）")
    ips = {str(info[4][0]) for info in infos if info[4]}
    if not ips:
        raise Denied(f"域名解析不到地址：{host}")
    for raw in sorted(ips):
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise Denied(f"无法识别的解析结果：{host} -> {raw}")
        if not ip.is_global:
            raise Denied(f"allow_public 只放行公网地址，拒绝内网/保留地址：{host} -> {raw}")


def _check_url(url: str, allow_public: bool) -> str:
    parsed = urlparse(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise Denied(f"只支持 http/https：{url}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise Denied(f"URL 缺 host：{url}")
    if host in _LOCAL_HOSTS:
        return host
    if not allow_public:
        raise Denied(f"默认只访问本机，公网需 allow_public=true：{host}")
    _public_ip(host)
    return host


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """每一跳重定向都重跑白名单/公网判定，不让 302 把请求带出边界。"""

    def __init__(self, allow_public: bool) -> None:
        super().__init__()
        self.allow_public = bool(allow_public)

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        _check_url(newurl, self.allow_public)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def probe(url: str, with_js: bool = False, allow_public: bool = False,
          timeout_s: float = 15.0, max_chars: int = MAX_OUTPUT_BYTES) -> Dict[str, Any]:
    """取状态码/标题/体积；with_js 时再用浏览器取 console 错误。"""
    host = _check_url(url, allow_public)
    out: Dict[str, Any] = {"ok": False, "url": url, "host": host,
                           "allow_public": bool(allow_public)}
    req = urllib.request.Request(url, headers={"User-Agent": "multi-agent/web_run"})
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_public))
    try:
        with opener.open(req, timeout=float(timeout_s)) as resp:
            raw = resp.read(4 * 1024 * 1024)
            charset = resp.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
            final_url = resp.geturl()
            out.update({"ok": True, "status": int(resp.status),
                        "content_type": resp.headers.get("Content-Type", ""),
                        "bytes": len(raw), "final_url": final_url,
                        "host": (urlparse(final_url).hostname or host).lower()})
    except urllib.error.HTTPError as exc:
        out.update({"ok": False, "status": int(exc.code), "error": "http_error"})
        return out
    except Denied as exc:
        # 重定向中途被拒也要如实标注 denied，不能降级成普通网络错误。
        out.update({"ok": False, "denied": True, "reason": str(exc)})
        return out
    except Exception as exc:  # noqa: BLE001
        out.update({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        return out

    scan = _PageScan()
    try:
        scan.feed(text)
    except Exception:  # noqa: BLE001 - 坏 HTML 不该让探测失败
        pass
    out.update({"title": scan.title.strip()[:200], "anchors": scan.anchors,
                "links": scan.links, "scripts": scan.scripts, "images": scan.images,
                "html_head": _tail(text[:max_chars], max_chars)})

    if with_js:
        out["js"] = _js_probe(url, timeout_s, allow_public)
    return out


_BROWSER_PASS_SCHEMES = {"data", "blob", "about", "chrome", "chrome-extension", "devtools"}


def _guard_browser_requests(page, allow_public: bool) -> Dict[str, Any]:
    """浏览器侧的白名单：页面跳转与子资源都按同一套 URL 规则放行/拦截。"""
    blocked: List[str] = []

    def _route(route, request) -> None:  # noqa: ANN001
        scheme = urlparse(request.url).scheme
        if scheme in _BROWSER_PASS_SCHEMES:
            route.continue_()
            return
        try:
            _check_url(request.url, allow_public)
        except Denied as exc:
            blocked.append(f"{request.url} -> {exc}"[:400])
            route.abort()
            return
        route.continue_()

    page.route("**/*", _route)
    return {"blocked": blocked}


def _js_probe(url: str, timeout_s: float, allow_public: bool = False) -> Dict[str, Any]:
    """用浏览器取运行时错误——这是 HTTP GET 拿不到的那一半。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "missing": "playwright", "error": str(exc)[:200]}
    console: List[str] = []
    page_errors: List[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox"])
            page = browser.new_page()
            guard = _guard_browser_requests(page, allow_public)
            page.on("console", lambda msg: console.append(f"{msg.type}: {msg.text}")
                    if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)[:300]))
            page.goto(url, timeout=float(timeout_s) * 1000, wait_until="load")
            title = page.title()
            final_url = page.url
            blocked = list(guard["blocked"])
            browser.close()
        return {"ok": True, "title": title, "final_url": final_url,
                "console_errors": console[:20], "page_errors": page_errors[:20],
                "error_count": len(console) + len(page_errors),
                "blocked_requests": blocked[:20]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                "console_errors": console[:20], "page_errors": page_errors[:20]}


# -------------------------------------------------------------------- screenshot
def screenshot(url: str, out: str, width: int = 1440, height: int = 900,
               full_page: bool = True, allow_public: bool = False,
               timeout_s: float = 20.0) -> Dict[str, Any]:
    """截一张真图；没有 chromium 就返回 missing，不写空白图。"""
    _check_url(url, allow_public)
    target = _resolve_out(out, must_end=".png")

    cached = _STATE.browser_probe()
    if cached is not None and not cached.get("ok"):
        return {"ok": False, "missing": "chromium", "url": url,
                "error": cached.get("error", ""),
                "hint": "playwright install chromium"}
    if cached is None:
        probe_result = _launch_once()
        _STATE.set_browser_probe(probe_result)
        if not probe_result.get("ok"):
            return {"ok": False, "missing": "chromium", "url": url,
                    "error": probe_result.get("error", ""),
                    "hint": "playwright install chromium"}

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "missing": "playwright", "error": str(exc)[:200]}

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": int(width), "height": int(height)})
            _guard_browser_requests(page, allow_public)
            page.goto(url, timeout=float(timeout_s) * 1000, wait_until="load")
            page.screenshot(path=str(target), full_page=bool(full_page))
            title = page.title()
            browser.close()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "url": url, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    if not target.exists():
        return {"ok": False, "url": url, "error": "screenshot_not_written",
                "path": str(target)}
    size = target.stat().st_size
    if size <= 0 or size > _PNG_MAX_BYTES:
        return {"ok": False, "url": url, "error": f"bad_png_size: {size}",
                "path": str(target)}
    return {"ok": True, "url": url, "path": str(target), "bytes": size,
            "width": int(width), "height": int(height), "full_page": bool(full_page),
            "title": title}


# ------------------------------------------------------------------- Hub 挂载
def _handler(action: str, fn) -> Any:  # noqa: ANN001
    def _call(params: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return fn(params, ctx)
        except Denied as exc:
            return {"ok": False, "denied": True, "action": action,
                    "reason": str(exc)}
    return _call


def _dispatch(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    params = params or {}
    if action == "check":
        return check(probe_browser=params.get("probe_browser", True))
    if action == "serve":
        return serve(params.get("root") or ".", int(params.get("port") or 0),
                     str(params.get("host") or "127.0.0.1"))
    if action == "stop":
        return stop(int(params.get("pid") or 0))
    if action == "list":
        return list_servers()
    if action == "probe":
        return probe(str(params.get("url") or ""),
                     bool(params.get("with_js")),
                     bool(params.get("allow_public")),
                     float(params.get("timeout_s") or 15.0))
    if action == "screenshot":
        return screenshot(str(params.get("url") or ""), str(params.get("out") or ""),
                          int(params.get("width") or 1440),
                          int(params.get("height") or 900),
                          bool(params.get("full_page", True)),
                          bool(params.get("allow_public")),
                          float(params.get("timeout_s") or 20.0))
    raise Denied(f"未知 web_run 动作：{action}")


_ACTIONS = ("check", "serve", "probe", "screenshot", "stop", "list")


def register(runtime, **kwargs: Any) -> None:  # noqa: ANN001
    """把 web_run 的动作挂到一个 AgentRuntime 上。"""
    for action in _ACTIONS:
        runtime.add_handler("web_run", action,
                            _handler(action, lambda p, c, a=action: _dispatch(a, p)))


def run_action(action: str, params: Dict[str, Any],
               agent_id: str = "local") -> Dict[str, Any]:
    """不经 Hub 直接调用（单测/本机用）。"""
    try:
        return _dispatch(action, params)
    except Denied as exc:
        return {"ok": False, "denied": True, "action": action, "reason": str(exc)}


__all__ = ["check", "serve", "stop", "list_servers", "probe", "screenshot",
           "register", "run_action", "DEFAULT_TIMEOUT"]