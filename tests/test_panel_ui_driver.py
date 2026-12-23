"""UI 任务驱动：URL/文件辅助函数与按 id 填窗口的分支（不启动真实浏览器）。"""
from __future__ import annotations

import base64
import sys
import types
from pathlib import Path

from multi_agent.panel import ui_driver


class FakeLocator:
    def __init__(self):
        self.waited = []
        self.files = []
        self.selected = []
        self.checked = []
        self.clicked = False

    def wait_for(self, state=None, timeout=None):
        self.waited.append((state, timeout))

    def set_input_files(self, paths):
        self.files.append(list(paths))

    def select_option(self, value):
        self.selected.append(value)

    def set_checked(self, value):
        self.checked.append(value)

    def click(self, timeout=None):
        self.clicked = True


class FakePage:
    def __init__(self, info=None):
        self.locator_obj = FakeLocator()
        self.calls = []
        self.info = info or {}

    def locator(self, selector):
        self.calls.append(("locator", selector))
        return self.locator_obj

    def evaluate(self, script, arg=None):
        self.calls.append(("evaluate", script[:12], arg))
        if "getElementById(id)" in script and "tag" in script:
            return self.info
        return None


def test_resolve_url_keeps_app_query():
    base = "http://127.0.0.1:8899/?app=tq"
    assert ui_driver._resolve_url(base, "/") == base
    assert ui_driver._resolve_url(base, "/x?y=1") == "http://127.0.0.1:8899/x?y=1"
    assert ui_driver._resolve_url("http://h:1/", "https://e/x") == "https://e/x"
    assert ui_driver._resolve_url("http://h:1", "/") == "http://h:1/"


def test_text_select_checkbox_windows(tmp_path):
    page = FakePage()
    assert ui_driver._apply_window(
        page, "quickGoal", {"type": "text", "value": "分析"}, 5000) == "text"
    assert page.calls[-1][0] == "evaluate"
    assert page.calls[-1][2] == ["quickGoal", "分析"]
    assert ui_driver._apply_window(
        page, "dRole", {"type": "select", "value": "M1"}, 5000) == "select"
    assert page.locator_obj.selected == ["M1"]
    assert ui_driver._apply_window(
        page, "flag", {"type": "checkbox", "value": True}, 5000) == "checkbox"
    assert page.locator_obj.checked == [True]


def test_file_window_accepts_path_and_base64(tmp_path):
    page = FakePage()
    img = tmp_path / "a.png"
    img.write_bytes(b"png-bytes")
    assert ui_driver._apply_window(
        page, "quickImages", {"type": "image", "path": str(img)}, 5000) == "image"
    assert page.locator_obj.files[-1] == [str(img)]
    cleanup = []
    data = base64.b64encode(b"inline-image").decode()
    assert ui_driver._apply_window(
        page, "quickImages",
        {"type": "file", "base64": data, "name": "x.png"}, 5000, cleanup) == "file"
    temp = page.locator_obj.files[-1][0]
    assert Path(temp).read_bytes() == b"inline-image"
    assert cleanup == [temp]
    Path(temp).unlink()


def test_auto_detects_file_input_and_rejects_bad_kind():
    page = FakePage({"tag": "input", "type": "file"})
    img = Path("/tmp/does-not-exist.png")
    # 文件不存在要报可读错误，不能静默点过去。
    try:
        ui_driver._apply_window(page, "quickImages", {"value": str(img)}, 5000)
    except ui_driver.UiAutomationError as e:
        assert "文件不存在" in str(e)
    else:  # pragma: no cover
        raise AssertionError("missing file must fail")


class FullFakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def wait_for(self, state=None, timeout=None):
        self.page.events.append(("wait", self.selector, state))

    def set_input_files(self, paths):
        self.page.events.append(("files", self.selector, list(paths)))

    def select_option(self, value):
        self.page.events.append(("select", self.selector, value))

    def set_checked(self, value):
        self.page.events.append(("check", self.selector, value))

    def click(self, timeout=None):
        self.page.events.append(("click", self.selector))


class FullFakePage:
    def __init__(self):
        self.events = []
        self.url = ""

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        self.events.append(("goto", url))

    def locator(self, selector):
        return FullFakeLocator(self, selector)

    def evaluate(self, script, arg=None):
        if "tag" in script and "type" in script:
            return {"tag": "input", "type": "text"}
        self.events.append(("evaluate", arg))
        return "CAPTURED"

    def wait_for_timeout(self, ms):
        self.events.append(("timeout", ms))

    def wait_for_selector(self, selector, timeout=None):
        self.events.append(("wait_selector", selector))

    def wait_for_function(self, js, timeout=None):
        self.events.append(("wait_js", js))

    def title(self):
        return "panel"


def test_run_ui_task_full_flow_with_fake_playwright(tmp_path, monkeypatch):
    page = FullFakePage()

    class FakeBrowser:
        def new_context(self):
            return FakeContext(page)

        def close(self):
            page.events.append(("browser_close",))

    class FakeContext:
        def __init__(self, p):
            self.page = p

        def set_extra_http_headers(self, headers):
            self.page.events.append(("headers", dict(headers)))

        def new_page(self):
            return self.page

    class FakePlaywright:
        class Chromium:
            def launch(self, headless=True):
                return FakeBrowser()
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    fake_api = types.ModuleType("playwright.sync_api")
    fake_api.sync_playwright = lambda: FakePlaywright()
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_api)
    img = tmp_path / "a.png"
    img.write_bytes(b"img")
    res = ui_driver.run_ui_task({
        "windows": {
            "quickGoal": {"type": "text", "value": "分析"},
            "quickImages": {"type": "image", "path": str(img)},
        },
        "next": {"action": "click", "id": "quickAssignBtn"},
        "wait": {"selector": "#lastSubmit a", "timeout": 10},
        "capture": {"goal": "quickGoal"},
    }, base_url="http://127.0.0.1:8899/?app=tq", token="tok")
    assert res["filled"] == ["quickGoal", "quickImages"]
    assert res["captured"] == {"goal": "CAPTURED"}
    assert ("goto", "http://127.0.0.1:8899/?app=tq") in page.events
    assert ("headers", {"X-Panel-Token": "tok"}) in page.events
    assert ("files", '[id="quickImages"]', [str(img)]) in page.events
    assert ("click", '[id="quickAssignBtn"]') in page.events
    assert ("wait_selector", "#lastSubmit a") in page.events
