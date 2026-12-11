"""web_run（互联网/前端开发）验收：自检、起服务、真访问、截图、停机、越界拒绝。

全程走真实进程与真实浏览器，不 mock —— 这个模块的价值就在「页面真跑起来」。
没有 chromium 的环境里，截图用例断言明确 degraded，不假装通过、也不 skip
（CI 的「不许靠 skip 变绿」闸门要求）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from multi_agent.integrations import tools_web as W  # noqa: E402

_PAGE = ("<html><head><title>演示页</title></head><body>"
         "<a href='#'>链</a><script src='x.js'></script></body></html>")


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_ALLOW", str(tmp_path))
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text(_PAGE, encoding="utf-8")
    return root


def test_check_给出可用与缺失清单():
    out = W.check(probe_browser=False)
    assert "available" in out and "missing" in out
    assert "python" in out["available"]


def test_起服务_真访问_再停掉(site):
    srv = W.serve(str(site))
    assert srv["ok"], srv
    assert srv["port"] > 0
    try:
        got = W.probe(srv["url"])
        assert got["ok"], got
        assert got["status"] == 200
        assert "演示页" in got["title"]
        assert got["anchors"] == 1 and got["scripts"] == 1
    finally:
        stopped = W.stop(srv["pid"])
        assert stopped["ok"]
    after = W.run_action("probe", {"url": srv["url"]})
    assert after["ok"] is False


def test_目录越界被拒(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_ALLOW", str(tmp_path / "只许这里"))
    out = W.run_action("serve", {"root": str(tmp_path)})
    assert out["ok"] is False and out.get("denied")


def test_默认不访问公网():
    out = W.run_action("probe", {"url": "https://example.com/"})
    assert out["ok"] is False and out.get("denied")
    assert "allow_public" in out["reason"]


def test_拒绝非_http_协议():
    out = W.run_action("probe", {"url": "file:///etc/passwd"})
    assert out["ok"] is False and out.get("denied")


def test_截图是真图不是空白(site):
    env = W.check(probe_browser=True)
    out_path = Path(site).parent / "shot.png"
    if not env.get("chromium"):
        # 缺浏览器不是「跳过」，而是必须明确 degraded：不写图、不假成功
        got = W.run_action("screenshot",
                           {"url": "http://127.0.0.1:1/", "out": str(out_path)})
        assert got["ok"] is False
        assert got.get("missing") == "chromium"
        assert not out_path.exists()
        return

    srv = W.serve(str(site))
    assert srv["ok"], srv
    try:
        got = W.run_action("screenshot",
                           {"url": srv["url"], "out": str(out_path)})
        assert got["ok"], got
        assert got["bytes"] > 0
        assert out_path.exists() and out_path.stat().st_size > 0
        assert out_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        W.stop(srv["pid"])


def test_截图输出必须落在白名单(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_ALLOW", str(tmp_path / "只许这里"))
    out = W.run_action("screenshot",
                       {"url": "http://127.0.0.1:1/", "out": str(tmp_path / "a.png")})
    assert out["ok"] is False and out.get("denied")

# ── SSRF 边界：allow_public 只放行公网，重定向/浏览器子请求逐跳重检
def test_allow_public_拒绝云元数据与内网IP():
    for url in ("http://169.254.169.254/latest/meta-data/",
                "http://10.0.0.1/", "http://192.168.1.1/", "http://100.64.0.1/"):
        with pytest.raises(W.Denied):
            W._check_url(url, True)


def test_allow_public_解析到内网的域名也拒(monkeypatch):
    def fake_getaddrinfo(host, *a, **k):
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(W.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(W.Denied):
        W._check_url("http://intranet.example/", True)


def test_allow_public_公网域名放行(monkeypatch):
    def fake_getaddrinfo(host, *a, **k):
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(W.socket, "getaddrinfo", fake_getaddrinfo)
    assert W._check_url("https://example.com/", True) == "example.com"


def test_重定向到内网被拒_不跟随302():
    import urllib.request

    handler = W._SafeRedirectHandler(allow_public=True)
    req = urllib.request.Request("http://127.0.0.1/")
    with pytest.raises(W.Denied):
        handler.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/")
    with pytest.raises(W.Denied):
        handler.redirect_request(req, None, 302, "Found", {},
                                 "http://127.0.0.1@10.0.0.1/")


def test_浏览器路由拦截内网子请求(monkeypatch):
    class _Req:
        def __init__(self, url):
            self.url = url

    class _Route:
        def __init__(self):
            self.state = ""

        def continue_(self):
            self.state = "continue"

        def abort(self):
            self.state = "abort"

    class _Page:
        def __init__(self):
            self.routes = []

        def route(self, pattern, fn):
            self.routes.append((pattern, fn))

    page = _Page()
    guard = W._guard_browser_requests(page, allow_public=True)
    pattern, fn = page.routes[0]
    assert pattern == "**/*"

    cases = [("data:image/png;base64,AA==", "continue"),
             ("about:blank", "continue"),
             ("http://169.254.169.254/latest/meta-data/", "abort"),
             ("http://10.0.0.1/", "abort")]
    for url, want in cases:
        route = _Route()
        fn(route, _Req(url))
        assert route.state == want, url
    assert len(guard["blocked"]) == 2
