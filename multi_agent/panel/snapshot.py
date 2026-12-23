"""静态快照：把面板页面导出成一个自包含 HTML（数据内联、双击即看）。

为什么要这个
------------
面板是个 HTTP 服务，正常情况下人用浏览器连它。但有三种场景连不上：

1. 服务跑在沙箱 / 内网机器上，外面没有端口映射（本仓库最常见的开发环境）；
2. 想「把这会儿的状态发给别人看一眼」，而不是让对方连你的机器；
3. 存档：某个时间点有多少 Agent、角色挂在哪、哪些角色不可派活。

这三种都不需要服务活着，需要的是**一份能自己打开的页面**。所以导出成单文件：
数据以 `window.__PANEL__` 内联，`fetch` 被替换成只读桩，按钮点了只会提示
「这是静态快照」——不假装能派活，也不悄悄改状态。

口径
----
- 页面长相与服务端完全同一份（复用 `ui.PANEL_HTML`），不维护两套模板；
- 默认按 profile 的 `hub.url` 探一次运行态，`offline=True` 时不探（避免快照等超时）；
- 快照只读：认领/派活/建角色在这个文件里都不生效。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from ..modes import list_modes
from .inventory import HubProbe, PanelState
from .ui import PANEL_HTML

_SCRIPT_ANCHOR = "<script>\nlet DATA = null"
_BODY_ANCHOR = "<body>\n"
_SCRIPT_SAFE = (("</", "<\\/"), ("<!--", "<\\!--"))


def _json_for_script(data: Any) -> str:
    """内联进 <script> 的 JSON：转义 `</` 与 `<!--`，防止提前闭合标签。"""
    text = json.dumps(data, ensure_ascii=False)
    for bad, good in _SCRIPT_SAFE:
        text = text.replace(bad, good)
    return text


def _banner(offline: bool, when: str) -> str:
    tip = ("静态快照（只读）· 生成时未连 Hub，运行态显示为未知"
           if offline else "静态快照（只读）")
    return ('<div style="position:sticky;top:0;z-index:9;background:#fff3cd;color:#5c4400;'
            'border-bottom:1px solid #e0c98a;padding:6px 22px;font-size:12.5px;'
            'margin:-18px -22px 12px">'
            f'{tip} · 同一份页面由 <code>multi-agent panel --profile …</code> 吐出 · '
            f'取数于 {when} · 按钮在这个文件里不会真的派活</div>')


def build_html(panel: Dict[str, Any], overview: Dict[str, Any], *,
               offline: bool = False, when: Optional[str] = None) -> str:
    """把清单灌进页面模板，返回可直接落盘的 HTML。"""
    when = when or datetime.now().strftime("%Y-%m-%d %H:%M")
    stub = ("<script>\n"
            f"window.__PANEL__ = {_json_for_script(panel)};\n"
            f"window.__OVERVIEW__ = {_json_for_script(overview)};\n"
            "window.fetch = async (url) => {\n"
            "  const u = String(url);\n"
            "  let body;\n"
            "  if (u.indexOf('/api/panel') >= 0) body = window.__PANEL__;\n"
            "  else if (u.indexOf('/api/overview') >= 0) body = window.__OVERVIEW__;\n"
            "  else body = {ok:false, error:'这是静态快照，不能真的派活/认领。"
            "起服务：multi-agent panel --profile …'};\n"
            "  return {ok:true, status:200, json: async () => body};\n};\n"
            "</script>\n")
    if _SCRIPT_ANCHOR not in PANEL_HTML:
        raise RuntimeError("页面模板缺少数据锚点，快照生成中止（模板被改过？）")
    html = PANEL_HTML.replace("__WAIT_JS_ALLOWED__", "false")
    html = html.replace(_SCRIPT_ANCHOR, stub + _SCRIPT_ANCHOR, 1)
    if _BODY_ANCHOR not in html:
        raise RuntimeError("页面模板缺少 <body> 锚点，快照生成中止")
    return html.replace(_BODY_ANCHOR, _BODY_ANCHOR + _banner(offline, when), 1)


def render_snapshot(profile_path: str, out_path: str, *, state_path: Optional[str] = None,
                    overlay: Optional[str] = None, offline: bool = False,
                    when: Optional[str] = None) -> Dict[str, Any]:
    """生成快照文件，返回 {path, bytes, counts, offline, when}。不启动 HTTP 服务。"""
    state = PanelState(profile_path, state_path=state_path, overlay=overlay,
                       hub=HubProbe("", offline=True) if offline else None,
                       queue_enabled=False)
    panel = state.snapshot()
    overview = {"ok": True, "profile": panel["profile"], "counts": panel["counts"],
                "hub": panel["hub"], "modes": list_modes()}
    html = build_html(panel, overview, offline=offline, when=when)
    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return {"path": str(out), "bytes": out.stat().st_size, "counts": panel["counts"],
            "offline": offline, "when": when or ""}
