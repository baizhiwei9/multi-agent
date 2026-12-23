"""面板页「输入窗口」的后端浏览器自动化。

任务库里一条 ``kind=ui`` 的任务 = 一次页面填表 + 下一步动作：

```json
{
  "windows": {
    "quickGoal": {"type": "text", "value": "分析今日半导体板块"},
    "quickImages": {"type": "image", "path": "/tmp/chart.png"},
    "dRole": {"type": "select", "value": "M1"}
  },
  "next": {"action": "click", "id": "quickAssignBtn"},
  "wait": {"selector": "#lastSubmit", "timeout": 15}
}
```

``windows`` 的 key 是面板页 DOM 里的元素 id；一条任务里的多个窗口（文本、图片、
文件、下拉、勾选）一次提交，worker 按 id 填好后触发 ``next``。浏览器只跑在服务端
（Playwright / Chromium），不要求页面保持打开。
"""
from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit


class UiAutomationError(RuntimeError):
    """浏览器自动化不可用或页面动作失败。"""


def _resolve_url(base_url: str, page: str) -> str:
    page = str(page or "/").strip() or "/"
    if page.startswith(("http://", "https://")):
        return page
    base = str(base_url or "").strip()
    if not base:
        raise UiAutomationError(
            "UI 任务没有可用的面板页地址：启动 panel 服务会自动设置；"
            "单独调用时请配置 task_queue.ui.base_url 或传 page 为绝对 URL")
    if page == "/":
        return base if base.endswith("/") or "?" in base else base + "/"
    parts = urlsplit(base)
    if page.startswith("/"):
        path_part, _, query_part = page.partition("?")
        return urlunsplit((parts.scheme, parts.netloc, path_part,
                           query_part or parts.query, ""))
    return base.rstrip("/") + "/" + page.lstrip("/")


def _css_id(value: str) -> str:
    # 面板页的窗口 id 都是普通标识符；这里仍对引号/反斜杠做兜底转义。
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _window_items(spec: Dict[str, Any]) -> List[Tuple[str, Any]]:
    windows = spec.get("windows")
    if isinstance(windows, dict):
        return [(str(k), v) for k, v in windows.items() if str(k).strip()]
    fields = spec.get("fields")
    if isinstance(fields, list):
        out: List[Tuple[str, Any]] = []
        for item in fields:
            if isinstance(item, dict) and str(item.get("id") or "").strip():
                out.append((str(item["id"]), item))
        return out
    return []


def _write_base64(data: str, suffix: str = "") -> str:
    raw = str(data or "")
    if raw.startswith("data:") and "," in raw:
        head, raw = raw.split(",", 1)
        if ";base64" in head:
            pass
        else:
            # data URL 非 base64：直接按文本写
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            tmp.write(raw.encode("utf-8"))
            tmp.close()
            return tmp.name
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception as e:  # noqa: BLE001
        raise UiAutomationError(f"图片 base64 解码失败：{e}") from e
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(blob)
    tmp.close()
    return tmp.name


def _file_paths(value: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """返回 (文件路径列表, 需要清理的临时文件列表)。"""
    paths: List[str] = []
    temps: List[str] = []
    raw_paths = value.get("paths")
    if isinstance(raw_paths, list):
        for p in raw_paths:
            paths.append(str(Path(str(p)).expanduser()))
    elif value.get("path"):
        paths.append(str(Path(str(value["path"])).expanduser()))
    elif value.get("value") and not (value.get("base64") or value.get("data")):
        raw_value = str(value["value"])
        if raw_value.startswith("data:"):
            value = dict(value, data=raw_value)
        else:
            paths.append(str(Path(raw_value).expanduser()))
    raw_data = value.get("base64") or value.get("data")
    if raw_data:
        name = str(value.get("name") or "")
        suffix = Path(name).suffix if name else ""
        tmp = _write_base64(str(raw_data), suffix)
        paths.append(tmp)
        temps.append(tmp)
    for p in paths:
        if not Path(p).exists():
            raise UiAutomationError(f"文件不存在：{p}")
    return paths, temps


def _apply_window(page: Any, window_id: str, value: Any, timeout_ms: int,
                  cleanup: Optional[List[str]] = None) -> str:
    loc = page.locator(f'[id="{_css_id(window_id)}"]')
    loc.wait_for(state="attached", timeout=timeout_ms)
    spec = value if isinstance(value, dict) else {"value": value}
    kind = str(spec.get("type") or spec.get("kind") or "auto").lower()
    if kind == "auto":
        info = page.evaluate(
            """(id) => {
                const el = document.getElementById(id);
                if (!el) return null;
                return {tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase()};
            }""", window_id)
        if not info:
            raise UiAutomationError(f"页面没有输入窗口：{window_id!r}")
        if info["tag"] == "select":
            kind = "select"
        elif info["type"] in ("file",):
            kind = "file"
        elif info["type"] in ("checkbox", "radio"):
            kind = "checkbox"
        else:
            kind = "text"
    if kind in ("file", "image"):
        paths, temps = _file_paths(spec)
        if cleanup is not None:
            cleanup.extend(temps)
        if not paths:
            raise UiAutomationError(f"窗口 {window_id!r} 没有文件路径或图片数据")
        loc.set_input_files(paths)
        return kind
    if kind in ("text", "textarea", "number", "password", "search"):
        text = str(spec.get("value") if "value" in spec else "")
        page.evaluate(
            """([id, value]) => {
                const el = document.getElementById(id);
                if (!el) throw new Error('missing element: ' + id);
                el.focus();
                if ('value' in el) el.value = value;
                else el.innerText = value;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""", [window_id, text])
        return kind
    if kind == "select":
        value_one = spec.get("value")
        if isinstance(value_one, list):
            loc.select_option([str(v) for v in value_one])
        else:
            loc.select_option(str(value_one if value_one is not None else ""))
        return kind
    if kind == "checkbox":
        check = bool(spec.get("value", True))
        loc.set_checked(check)
        return kind
    raise UiAutomationError(f"窗口 {window_id!r} 的类型不支持：{kind!r}")


def run_ui_task(spec: Dict[str, Any], *, base_url: str = "",
                token: str = "", default_timeout: float = 60.0) -> Dict[str, Any]:
    """在面板页上按 id 填输入窗口并执行下一步；返回结果摘要。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover - 环境相关
        raise UiAutomationError(
            "UI 任务需要 Playwright：pip install playwright && playwright install chromium"
        ) from e
    spec = spec if isinstance(spec, dict) else {}
    url = _resolve_url(base_url, str(spec.get("page") or spec.get("url") or "/"))
    timeout_s = float(spec.get("timeout") or default_timeout)
    timeout_ms = int(max(1000, timeout_s * 1000))
    windows = _window_items(spec)
    if not windows:
        raise UiAutomationError("UI 任务没有 windows（没有任何输入窗口 id）")
    cleanup: List[str] = []
    filled: List[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                if token:
                    context.set_extra_http_headers({"X-Panel-Token": str(token)})
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                for window_id, value in windows:
                    kind = _apply_window(page, window_id, value, timeout_ms, cleanup)
                    filled.append(window_id)
                    _ = kind
                nxt = spec.get("next") or {}
                if isinstance(nxt, str):
                    nxt = {"action": "click", "id": nxt}
                action = str(nxt.get("action") or ("click" if nxt.get("id") else "none")).lower()
                if action == "click" and nxt.get("id"):
                    target = page.locator(f'[id="{_css_id(str(nxt["id"]))}"]')
                    target.wait_for(state="visible", timeout=timeout_ms)
                    target.click(timeout=timeout_ms)
                elif action not in ("none", "click"):
                    raise UiAutomationError(f"next.action 不支持：{action!r}")
                wait = spec.get("wait") or nxt.get("wait") or {}
                if isinstance(wait, dict) and wait:
                    wait_ms = int(max(1000, float(wait.get("timeout") or timeout_s) * 1000))
                    if wait.get("selector"):
                        page.wait_for_selector(str(wait["selector"]), timeout=wait_ms)
                    elif wait.get("js"):
                        page.wait_for_function(str(wait["js"]), timeout=wait_ms)
                else:
                    page.wait_for_timeout(300)
                captured: Dict[str, Any] = {}
                cap = spec.get("capture")
                if isinstance(cap, dict):
                    for key, wid in cap.items():
                        captured[str(key)] = page.evaluate(
                            """(id) => {
                                const el = document.getElementById(id);
                                return el ? (('value' in el) ? el.value : el.innerText) : null;
                            }""", str(wid))
                result = {"url": page.url, "title": page.title(),
                          "filled": filled, "captured": captured}
                return result
            finally:
                browser.close()
    except UiAutomationError:
        raise
    except Exception as e:  # noqa: BLE001
        raise UiAutomationError(f"页面自动化失败：{type(e).__name__}: {e}") from e
    finally:
        for path in cleanup:
            try:
                os.unlink(path)
            except OSError:
                pass
