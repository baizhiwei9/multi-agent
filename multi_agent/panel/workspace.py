"""公司视图（workspace）：把多个项目/应用挂到同一张面板上。

为什么是「应用 + 连接器」而不是给每个项目写子类
------------------------------------------------
- 项目代码（`examples/detective_panel`、`projects/trade/futures_balance.py` …）
  继续独立存在，不继承面板、不反向依赖 UI；
- 每个应用只需要一份 profile（Agent / 角色 / 技能 / 知识库 / 模型）和
  一个连接器名，当前只有通用连接器 `hub`：读该应用 profile 的 Hub，
  按角色取任务历史与 usage 账本；
- 以后要接某个项目的专有数据（比如 debate 的整局结果），在连接器层加，
  不用动项目本身，也不用复制一份管理页面。

启动：
    multi-agent panel --workspace config/panel_workspace.yaml
"""
from __future__ import annotations

import html
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore

from .inventory import HubProbe, PanelState


class WorkspaceError(ValueError):
    """workspace 配置本身不合法。"""


@dataclass
class AppSpec:
    id: str
    title: str = ""
    profile_path: str = ""
    connector: str = "hub"
    description: str = ""


@dataclass
class Workspace:
    name: str
    title: str = ""
    description: str = ""
    source: str = ""
    apps: List[AppSpec] = field(default_factory=list)


def _resolve_path(raw: str, workspace_dir: Path) -> Path:
    """profile 路径：绝对路径 / 相对 workspace / 相对仓库根 / 按 profile 名补全。"""
    repo_root = Path(__file__).resolve().parents[2]
    text = str(raw).strip()
    candidate = Path(text).expanduser()
    tries: List[Path] = []
    if candidate.is_absolute():
        tries.append(candidate)
    else:
        tries += [Path.cwd() / candidate, workspace_dir / candidate,
                  workspace_dir.parent / candidate, repo_root / candidate]
        if not candidate.suffix:
            tries.append(repo_root / "config" / "profiles" / (text + ".yaml"))
    for path in tries:
        if path.exists():
            return path.resolve()
    raise WorkspaceError(f"profile 不存在：{raw!r}（workspace 在 {workspace_dir}）")


def load_workspace(path: str) -> Workspace:
    if yaml is None:  # pragma: no cover
        raise WorkspaceError("需要 PyYAML：pip install pyyaml")
    src = Path(path).expanduser().resolve()
    if not src.exists():
        raise WorkspaceError(f"workspace 不存在：{src}")
    raw = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise WorkspaceError("workspace 顶层应为映射")
    apps_raw = raw.get("apps") or []
    if not isinstance(apps_raw, list) or not apps_raw:
        raise WorkspaceError("workspace.apps 不能为空")
    ws = Workspace(
        name=str(raw.get("workspace") or src.stem),
        title=str(raw.get("title") or ""),
        description=str(raw.get("description") or ""),
        source=str(src),
    )
    seen: set = set()
    for item in apps_raw:
        if not isinstance(item, dict):
            raise WorkspaceError("apps[] 每项应为映射")
        app_id = str(item.get("id") or "").strip()
        profile = str(item.get("profile") or "").strip()
        if not app_id or not profile:
            raise WorkspaceError("apps[] 每项需要 id 与 profile")
        if app_id in seen:
            raise WorkspaceError(f"应用 id 重复：{app_id!r}")
        connector = str(item.get("connector") or "hub").strip()
        if connector not in ("hub",):
            raise WorkspaceError(f"应用 {app_id} 的 connector 未知：{connector!r}（可选：hub）")
        seen.add(app_id)
        ws.apps.append(AppSpec(
            id=app_id,
            title=str(item.get("title") or app_id),
            profile_path=str(_resolve_path(profile, src.parent)),
            connector=connector,
            description=str(item.get("description") or ""),
        ))
    return ws


class WorkspaceState:
    """多个应用的面板状态；每个应用各自一个 PanelState（各自 hub / overlay / state）。"""

    def __init__(self, workspace_path: str, *, offline: bool = False):
        self.workspace = load_workspace(workspace_path)
        self.offline = bool(offline)
        self.apps: Dict[str, PanelState] = {}
        for app in self.workspace.apps:
            hub = HubProbe("", offline=True) if offline else None
            self.apps[app.id] = PanelState(app.profile_path, hub=hub)
        self._app_meta = {a.id: a for a in self.workspace.apps}

    def app(self, app_id: str) -> Optional[PanelState]:
        return self.apps.get(app_id)

    def default_app_id(self) -> str:
        return self.workspace.apps[0].id

    def snapshot(self) -> Dict[str, Any]:
        apps: List[Dict[str, Any]] = []
        totals = {"agents": 0, "roles": 0, "deployable_roles": 0, "tasks": 0}
        for app in self.workspace.apps:
            state = self.apps[app.id]
            snap = state.snapshot()
            for key in totals:
                totals[key] += int((snap.get("counts") or {}).get(key) or 0)
            apps.append({
                "id": app.id, "title": app.title, "description": app.description,
                "connector": app.connector,
                "profile": snap.get("profile"), "counts": snap.get("counts"),
                "hub": snap.get("hub"), "roles": snap.get("roles"),
                "activity": snap.get("activity"), "cost": snap.get("cost"),
                "warnings": snap.get("warnings"),
            })
        return {
            "workspace": {"name": self.workspace.name, "title": self.workspace.title,
                          "description": self.workspace.description,
                          "source": self.workspace.source, "offline": self.offline},
            "apps": apps,
            "counts": totals,
        }


def _esc(value: Any) -> str:
    return html.escape(str(value or ""))


def _hub_badge(hub: Dict[str, Any]) -> str:
    if hub.get("offline"):
        return '<span class="badge">离线导出 · 运行态未知</span>'
    if not hub.get("configured"):
        return '<span class="badge">Hub 未配置</span>'
    if hub.get("online"):
        return (f'<span class="badge ok">Hub 在线 · {int(hub.get("agents_alive") or 0)} Agent · '
                f'{int(hub.get("tasks_running") or 0)} 在跑</span>')
    return f'<span class="badge bad">Hub 离线</span>'


def _role_cost(cost: Dict[str, Any]) -> Dict[str, float]:
    return {str(r.get("role")): float(r.get("total") or 0)
            for r in (cost.get("roles") or [])}


def _money(value: Any, code: str = "CNY") -> str:
    prefix = "¥" if (code or "CNY") == "CNY" else f"{code} "
    return f"{prefix}{float(value or 0):.4f}"


def render_company_html(ws: Dict[str, Any], *, links: bool = True,
                        token: Optional[str] = None,
                        title: str = "我的公司 · Multi-Agent") -> str:
    """把 workspace 快照渲染成一张页面（服务端首页；也可直接做离线快照）。"""
    ws_info = ws.get("workspace") or {}
    apps = ws.get("apps") or []
    cards: List[str] = []
    for app in apps:
        pid = app.get("id")
        prof = app.get("profile") or {}
        counts = app.get("counts") or {}
        cost = app.get("cost") or {}
        lr = cost.get("latest_round") or {}
        role_cost = _role_cost(cost)
        roles = app.get("roles") or []
        role_rows = []
        for role in roles:
            act = role.get("last_activity") or {}
            role_rows.append(
                "<tr>"
                f"<td><b>{_esc(role.get('name'))}</b>"
                f"<div class='muted'>{_esc(role.get('title'))}</div></td>"
                f"<td>{_esc(role.get('state') or 'idle')}</td>"
                f"<td>{_esc(role.get('agent') or '-')}</td>"
                f"<td>{_esc(act.get('action') or '-')}</td>"
                f"<td class='muted'>{_esc(act.get('created_iso') or '-')}</td>"
                f"<td class='muted'>{_esc(act.get('summary') or act.get('error') or '')}</td>"
                f"<td>{_money(role_cost.get(str(role.get('name')), 0), cost.get('currency'))}</td>"
                "</tr>")
        link = (f'<a href="/?app={_esc(pid)}&token={_esc(token)}">进入这个应用 →</a>'
                if links and token else
                (f'<a href="/?app={_esc(pid)}">进入这个应用 →</a>' if links else ""))
        cards.append(
            "<section class='card'>"
            f"<h2>{_esc(app.get('title') or pid)} "
            f"<code class='muted'>{_esc(pid)}</code> "
            f"<span class='badge'>{_esc(app.get('connector') or 'hub')}</span> "
            f"{_hub_badge(app.get('hub') or {})} {link}</h2>"
            f"<div class='muted'>{_esc(app.get('description') or prof.get('description') or '')}</div>"
            "<div class='metrics'>"
            f"<div class='metric'><b>{counts.get('agents', 0)}</b><span>Agent 小组</span></div>"
            f"<div class='metric'><b>{counts.get('roles', 0)}</b><span>角色（员工）</span></div>"
            f"<div class='metric'><b>{counts.get('deployable_roles', 0)}/{counts.get('roles', 0)}</b>"
            "<span>可派活</span></div>"
            f"<div class='metric'><b>{_money(lr.get('total'), cost.get('currency'))}</b>"
            f"<span>最近一轮费用 · {_esc(lr.get('round') or '-')}</span></div>"
            f"<div class='metric'><b>{_money(cost.get('total'), cost.get('currency'))}</b>"
            f"<span>近 {int(cost.get('window_hours') or 0)} 小时</span></div>"
            "</div>"
            + (f"<div class='sub warn'>注意：{'；'.join(_esc(w) for w in app.get('warnings') or [])}</div>"
               if app.get("warnings") else "")
            + "<div style='overflow:auto'><table><thead><tr><th>角色</th><th>状态</th>"
              "<th>Agent</th><th>最近动作</th><th>时间</th><th>最近产出</th><th>角色费用</th>"
              "</tr></thead><tbody>"
            + ("".join(role_rows) or "<tr><td colspan='7' class='muted'>这个应用还没有角色</td></tr>")
            + "</tbody></table></div></section>"
        )
    body = "".join(cards) or "<div class='muted'>workspace 里还没有应用</div>"
    offline_banner = ""
    if ws_info.get("offline"):
        offline_banner = ("<div class='banner'>静态快照（只读）· 生成时未连 Hub，"
                          "运行态显示为未知 · 按钮不会真的派活</div>")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(ws_info.get('title') or title)}</title>
<style>
:root {{ color-scheme: light dark; --bg:#f6f7f9; --fg:#1b1c1f; --card:#fff; --line:#8883;
         --muted:#6a6b70; --green:#1a7f37; --red:#b42318; --amber:#9a6700; --blue:#0b6bcb; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#141416; --fg:#e9e9ec; --card:#1d1d21; --muted:#9a9aa2; --line:#5554; }}
}}
body {{ font:14px/1.55 -apple-system,"Segoe UI","Noto Sans SC",sans-serif; margin:0;
        padding:18px 22px 70px; background:var(--bg); color:var(--fg); }}
h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:0 0 6px; }}
.top {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:12px; }}
.badge {{ font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--line);
          color:var(--muted); white-space:nowrap; }}
.badge.ok {{ color:var(--green); border-color:var(--green); }}
.badge.bad {{ color:var(--red); border-color:var(--red); }}
.muted {{ color:var(--muted); }} .warn {{ color:var(--amber); }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
         padding:12px 14px; margin:12px 0; }}
.metrics {{ display:flex; gap:8px; flex-wrap:wrap; margin:10px 0; }}
.metric {{ border:1px solid var(--line); border-radius:8px; padding:6px 11px; min-width:94px; }}
.metric b {{ display:block; font-size:17px; }} .metric span {{ font-size:11.5px; color:var(--muted); }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th, td {{ text-align:left; padding:5px 8px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ color:var(--muted); font-size:12px; }} code, .mono {{ font-family:ui-monospace,Menlo,monospace; font-size:12px; }}
a {{ color:var(--blue); text-decoration:none; }}
.banner {{ position:sticky; top:0; z-index:9; background:#fff3cd; color:#5c4400;
           border-bottom:1px solid #e0c98a; padding:6px 22px; font-size:12.5px;
           margin:-18px -22px 12px; }}
</style></head>
<body>
{offline_banner}
<div class="top">
  <h1>{_esc(ws_info.get('title') or ws_info.get('name') or title)}</h1>
  <span class="badge">workspace {_esc(ws_info.get('name'))}</span>
  <span class="badge">应用 {len(apps)}</span>
</div>
<div class="muted">{_esc(ws_info.get('description') or '')}</div>
{body}
</body></html>
"""


def render_workspace_snapshot(workspace_path: str, out_path: str, *,
                              offline: bool = False,
                              when: Optional[str] = None) -> Dict[str, Any]:
    """把公司视图导成单文件 HTML（数据已在生成时读取，打开不再连 Hub）。"""
    state = WorkspaceState(workspace_path, offline=offline)
    snap = state.snapshot()
    snap.setdefault("workspace", {})["generated_at"] = when or datetime.now().strftime(
        "%Y-%m-%d %H:%M")
    html_text = render_company_html(snap, links=False)
    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_text, encoding="utf-8")
    return {"path": str(out), "bytes": out.stat().st_size,
            "counts": snap["counts"], "offline": offline, "when": when or "",
            "apps": [a["id"] for a in snap["apps"]]}
