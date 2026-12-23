"""面板任务库的本地文件读取与 wait.js 执行收口（issue #207）。

四道闸：附件路径白名单、wait.js 默认禁用、CORS 只认同源/白名单、默认强制 token。
"""
from __future__ import annotations

import json
import stat
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from multi_agent.panel.inventory import PanelState
from multi_agent.panel.server import PanelServer


BASE = """
profile: tq
models: {fast: {kind: judge, model: "m", provider: "x"}}
agents: [{id: a1, model: fast, roles: [r1]}]
roles: [{name: r1, agent: a1, actions: [argue]}]
task_queue:
  backend: sqlite
  path: queue.db
  concurrency: 2
  nightly: ""
"""


def _write_profile(tmp_path: Path, yaml_text: str = BASE) -> Path:
    src = tmp_path / "p.yaml"
    src.write_text(yaml_text, encoding="utf-8")
    return src


def _state(tmp_path: Path, yaml_text: str = BASE) -> PanelState:
    return PanelState(str(_write_profile(tmp_path, yaml_text)),
                      state_path=str(tmp_path / "s.json"))


def _outside(tmp_path: Path) -> Path:
    """一个一定不在默认可读根（profile 目录/state 目录）里的文件。"""
    for cand in ("/etc/hostname", "/etc/hosts", "/proc/version"):
        p = Path(cand)
        if p.exists():
            assert tmp_path not in p.parents
            return p
    raise RuntimeError("找不到可用于越界测试的系统文件")


def _server(tmp_path: Path, yaml_text: str = BASE, **kw) -> PanelServer:
    src = _write_profile(tmp_path, yaml_text)
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"),
                      require_token=False, **kw)
    srv.start_background()
    return srv


def _get(url: str, headers: dict | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    return urllib.request.urlopen(req, timeout=5)  # noqa: S310


def _post(url: str, body: dict):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=5)  # noqa: S310


# ---------------------------------------------------------------- 附件白名单
def test_ui_upload_roots_allow_only_upload_dir(tmp_path):
    st = _state(tmp_path)
    uploads = tmp_path / ".panel_uploads"
    uploads.mkdir()
    img = uploads / "a.png"
    img.write_bytes(b"img")
    ok = st.enqueue_ui_task({"windows": {"w": {"type": "image", "path": str(img)}},
                             "next": "go"})
    assert ok["ok"] is True and ok["task"]["kind"] == "ui"

    # profile 目录本身不再默认可读：配置旁边的文件 / 凭据不能借 UI 任务读走。
    sibling = tmp_path / "sibling.png"
    sibling.write_bytes(b"secret")
    bad_sibling = st.enqueue_ui_task({
        "windows": {"w": {"type": "image", "path": str(sibling)}},
        "next": "go"})
    assert bad_sibling["ok"] is False
    assert "允许读取的范围" in bad_sibling["error"]

    bad = st.enqueue_ui_task({"windows": {"w": {"type": "image",
                                                "path": str(_outside(tmp_path))}},
                              "next": "go"})
    assert bad["ok"] is False and bad["code"] == "bad_request"
    assert "允许读取的范围" in bad["error"]
    # 越界任务不落地，队列里只有刚才那条。
    assert st.task_queue_snapshot()["counts"]["queued"] == 1


def test_ui_value_path_is_also_whitelisted(tmp_path):
    """`value` 不以 data: 开头时也被当路径读（带 files:[] 或 files[].value 时才走到）。"""
    st = _state(tmp_path)
    out = str(_outside(tmp_path))
    bad = st.enqueue_ui_task({"windows": {"w": {"type": "text", "files": [],
                                                "value": out}},
                              "next": "go"})
    assert bad["ok"] is False and "允许读取的范围" in bad["error"]

    bad2 = st.enqueue_ui_task({"windows": {"w": {"type": "text",
                                                 "files": [{"value": out}]}},
                               "next": "go"})
    assert bad2["ok"] is False and "允许读取的范围" in bad2["error"]

    uploads = tmp_path / ".panel_uploads"
    uploads.mkdir()
    inside = uploads / "b.png"
    inside.write_bytes(b"v")
    ok = st.enqueue_ui_task({"windows": {"w": {"type": "text", "files": [],
                                               "value": str(inside)}},
                             "next": "go"})
    assert ok["ok"] is True
    inline = st.enqueue_ui_task({"windows": {"w": {"type": "text", "files": [],
                                                   "value": "data:text/plain;base64,dg=="}},
                                 "next": "go"})
    assert inline["ok"] is True


def test_ui_upload_roots_config_override(tmp_path):
    only = tmp_path / "only"
    only.mkdir()
    yaml_text = BASE.replace('nightly: ""', 'nightly: ""\n  ui_upload_roots: [only]')
    st = _state(tmp_path, yaml_text)
    inside = only / "c.png"
    inside.write_bytes(b"c")
    assert st.enqueue_ui_task({"windows": {"w": {"type": "image",
                                                 "paths": [str(inside)]}},
                               "next": "go"})["ok"] is True
    sibling = tmp_path / "d.png"
    sibling.write_bytes(b"d")
    bad = st.enqueue_ui_task({"windows": {"w": {"type": "image", "path": str(sibling)}},
                              "next": "go"})
    assert bad["ok"] is False and "允许读取的范围" in bad["error"]


def test_ui_upload_dir_custom_and_empty_roots(tmp_path):
    uploads = tmp_path / "my-uploads"
    uploads.mkdir()
    img = uploads / "e.png"
    img.write_bytes(b"e")
    yaml_text = BASE.replace('nightly: ""', 'nightly: ""\n  ui_upload_dir: my-uploads')
    st = _state(tmp_path, yaml_text)
    assert st.enqueue_ui_task({"windows": {"w": {"type": "image",
                                                 "path": str(img)}},
                               "next": "go"})["ok"] is True
    assert st.ui_upload_dir() == uploads.resolve()

    deny = _state(tmp_path, BASE.replace('nightly: ""',
                                         'nightly: ""\n  ui_upload_roots: []'))
    assert deny.enqueue_ui_task({"windows": {"w": {"type": "image",
                                                   "path": str(img)}},
                                 "next": "go"})["ok"] is False


def test_http_enqueue_entry_also_enforces_roots(tmp_path):
    """`/api/task-queue`（不是 /ui）同样走附件读取，越界必须一样被拦。"""
    srv = _server(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            _post(srv.url + "/api/task-queue",
                  {"windows": {"w": {"type": "image",
                                     "path": str(_outside(tmp_path))}},
                   "next": "go"})
        assert err.value.code == 409
        assert json.loads(err.value.read().decode())["code"] == "bad_request"
    finally:
        srv.stop()


# ---------------------------------------------------------------- wait.js
def test_wait_js_disabled_by_default(tmp_path):
    st = _state(tmp_path)
    bad = st.enqueue_ui_task({"windows": {"w": "x"}, "next": "go",
                              "wait": {"js": "document.title.length > 0",
                                       "timeout": 2}})
    assert bad["ok"] is False and bad["code"] == "bad_request"
    assert "wait.js" in bad["error"]

    yaml_text = BASE.replace('nightly: ""', 'nightly: ""\n  allow_wait_js: true')
    st2 = _state(tmp_path, yaml_text)
    assert st2.enqueue_ui_task({"windows": {"w": "x"}, "next": "go",
                                "wait": {"js": "document.title.length > 0",
                                         "timeout": 2}})["ok"] is True


def test_declarative_wait_still_allowed(tmp_path):
    st = _state(tmp_path)
    ok = st.enqueue_ui_task({"windows": {"w": "x"}, "next": "go",
                             "wait": {"selector": "#done", "text": "完成",
                                      "visible": True, "timeout": 5}})
    assert ok["ok"] is True
    assert ok["task"]["params"]["wait"]["selector"] == "#done"


# ---------------------------------------------------------------- CORS / token
def test_cors_only_same_origin(tmp_path):
    srv = _server(tmp_path)
    try:
        with _get(srv.url + "/healthz",
                  {"Origin": "http://evil.example"}) as r:
            assert r.headers.get("Access-Control-Allow-Origin") is None
        with _get(srv.url + "/healthz", {"Origin": srv.url}) as r:
            assert r.headers.get("Access-Control-Allow-Origin") == srv.url
    finally:
        srv.stop()


def test_panel_requires_token_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PANEL_TOKEN", raising=False)
    monkeypatch.delenv("MULTI_AGENT_PANEL_NO_TOKEN", raising=False)
    monkeypatch.delenv("MULTI_AGENT_PANEL_TOKEN_FILE", raising=False)
    src = _write_profile(tmp_path)
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"))
    srv.start_background()
    try:
        assert srv.require_token is True and srv.token
        token_file = Path(str(src) + ".panel_token")
        assert token_file.read_text(encoding="utf-8").strip() == srv.token
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(srv.url + "/api/panel")
        assert err.value.code == 401
        with _get(srv.url + "/api/panel",
                  {"X-Panel-Token": srv.token}) as r:
            assert json.loads(r.read().decode())["ok"] is True
    finally:
        srv.stop()


def test_no_token_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PANEL_TOKEN", raising=False)
    monkeypatch.setenv("MULTI_AGENT_PANEL_NO_TOKEN", "1")
    src = _write_profile(tmp_path)
    srv = PanelServer(str(src), port=0, state_path=str(tmp_path / "s.json"))
    srv.start_background()
    try:
        assert srv.require_token is False and srv.token is None
        assert not Path(str(src) + ".panel_token").exists()
        with _get(srv.url + "/api/panel") as r:
            assert json.loads(r.read().decode())["ok"] is True
    finally:
        srv.stop()


def test_workspace_token_file_sits_next_to_workspace_file(tmp_path, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PANEL_TOKEN", raising=False)
    monkeypatch.delenv("MULTI_AGENT_PANEL_NO_TOKEN", raising=False)
    monkeypatch.delenv("MULTI_AGENT_PANEL_TOKEN_FILE", raising=False)
    src = _write_profile(tmp_path)
    ws = tmp_path / "ws.yaml"
    ws.write_text(f"""
workspace: demo
title: 园区
apps:
  - id: tq
    profile: {src}
    """, encoding="utf-8")
    srv = PanelServer(workspace=str(ws), port=0)
    srv.start_background()
    try:
        assert srv.require_token is True and srv.token
        token_file = Path(str(ws) + ".panel_token")
        assert token_file.read_text(encoding="utf-8").strip() == srv.token
        assert not (ws / ".panel_token").exists()
    finally:
        srv.stop()


def test_page_renders_wait_js_flag(tmp_path):
    srv = _server(tmp_path)
    try:
        with _get(srv.url + "/") as r:
            assert "const WAIT_JS_ALLOWED = false;" in r.read().decode()
    finally:
        srv.stop()
    yaml_text = BASE.replace('nightly: ""', 'nightly: ""\n  allow_wait_js: true')
    srv2 = _server(tmp_path, yaml_text)
    try:
        with _get(srv2.url + "/") as r:
            assert "const WAIT_JS_ALLOWED = true;" in r.read().decode()
    finally:
        srv2.stop()
