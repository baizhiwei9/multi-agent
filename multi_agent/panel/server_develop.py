"""园区管理台的 Server Develop 页面：管理运行记录 + 服务端渲染页面。"""
from __future__ import annotations

import html
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..integrations import server_develop as SD
from ..integrations import server_develop_tools as SD_TOOLS

TITLE = "Server Develop"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_path(raw: Any, bases: List[Path]) -> Optional[Path]:
    text = str(raw or "").strip()
    if not text:
        return None
    p = Path(text).expanduser()
    if p.is_absolute():
        return p
    for base in bases:
        candidate = base / p
        if candidate.exists():
            return candidate.resolve()
    return (bases[0] / p).resolve() if bases else p.resolve()


class ServerDevelopManager:
    """运行 Server Develop 流程，并把运行记录落到 ``work_root/<run_id>/run.json``。"""

    def __init__(self, *, workspace_source: str, config: Optional[Dict[str, Any]] = None,
                 base_path: str = "", developer_factory=None):
        self.config = dict(config or {})
        self.base_path = str(base_path or "").rstrip("/")
        self.developer_factory = developer_factory
        ws_path = Path(workspace_source).expanduser().resolve()
        repo_root = Path(__file__).resolve().parents[2]
        self._bases = [ws_path.parent, repo_root, Path.cwd()]
        raw = self.config
        self.enabled = bool(raw.get("enabled", True))
        self.title = str(raw.get("title") or TITLE)
        self.max_rounds = self._int(raw.get("max_rounds"), 3, SD.MIN_ROUNDS, SD.MAX_ROUNDS)
        self.stage = str(raw.get("stage") or "release")
        self.provider = str(raw.get("provider")
                            or os.environ.get("AK_DSH_LLM_PROVIDER")
                            or "deepseek-official")
        self.model = str(raw.get("model")
                         or os.environ.get("AK_DSH_LLM_MODEL")
                         or "deepseek-flash")
        self.permission_mode = str(raw.get("permission_mode")
                                   or os.environ.get("DSH_PERMISSION_MODE")
                                   or "workspace-write")
        self.timeout_s = self._float(raw.get("timeout_s"), 900.0, 60.0, 3600.0)
        self.dsh_home = raw.get("dsh_home") or os.environ.get("DSH_HOME") or None
        default_repo = repo_root / "examples" / "server_develop" / "fixture" / "repo"
        default_ticket = repo_root / "examples" / "server_develop" / "fixture" / "ticket.json"
        self.source_repo = _resolve_path(raw.get("repo_root") or default_repo, self._bases)
        # repo_root 白名单：默认 workspace 父目录与框架仓库根，配置可追加；
        # 所有 HTTP 传入的 repo_root 都必须 resolve 后落在允许根内（防符号链接逃逸）。
        allowed_raw = raw.get("allowed_repo_roots")
        if isinstance(allowed_raw, str):
            allowed_raw = [allowed_raw]
        elif not isinstance(allowed_raw, (list, tuple)):
            allowed_raw = []
        allowed_roots: List[Path] = []
        for item in list(allowed_raw) + [ws_path.parent, repo_root]:
            if not str(item or "").strip():
                continue
            try:
                candidate = _resolve_path(item, self._bases)
                if candidate is not None and candidate.exists():
                    allowed_roots.append(candidate.resolve())
            except OSError:
                continue
        if self.source_repo is not None and self.source_repo.exists():
            allowed_roots.append(self.source_repo.resolve())
        self._allowed_repo_roots: List[Path] = []
        for root in allowed_roots:
            if root not in self._allowed_repo_roots:
                self._allowed_repo_roots.append(root)
        self.demo_ticket = _resolve_path(raw.get("demo_ticket") or default_ticket, self._bases)
        self.work_root = _resolve_path(
            raw.get("work_root") or (ws_path.parent / "server-develop"), self._bases)
        self.work_root.mkdir(parents=True, exist_ok=True)
        self._runs: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._load_existing()

    @staticmethod
    def _int(value: Any, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _float(value: Any, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _json_safe(value: Dict[str, Any]) -> Dict[str, Any]:
        return json.loads(json.dumps(value, ensure_ascii=False))

    def _run_file(self, run_id: str) -> Path:
        return self.work_root / run_id / "run.json"

    def _load_existing(self) -> None:
        for path in sorted(self.work_root.glob("*/run.json")):
            try:
                run = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(run, dict) or not run.get("id"):
                continue
            # 上一个进程中断时留下的 running 记录不能假装还在跑。
            if run.get("status") in ("queued", "preparing", "running",
                                     "reworking", "publishing"):
                run["status"] = "failed"
                run["phase"] = "done"
                if not run.get("error"):
                    run["error"] = "面板服务重启，本次运行已中断（工作副本与已产生报告保留）"
                run["finished_at"] = run.get("finished_at") or _utc_now()
            self._runs[str(run["id"])] = run

    def save(self, run: Dict[str, Any]) -> None:
        with self._lock:
            self._runs[str(run["id"])] = run
            path = self._run_file(str(run["id"]))
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name("run.json.tmp")
            tmp.write_text(json.dumps(run, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, path)

    def _update(self, run_id: str, data: Dict[str, Any]) -> None:
        with self._lock:
            record = dict(data or {})
            record["id"] = run_id
            record.setdefault("demo", bool(self._runs.get(run_id, {}).get("demo")))
            self.save(record)

    def config_snapshot(self) -> Dict[str, Any]:
        demo_requirement = ""
        if self.demo_ticket and self.demo_ticket.is_file():
            try:
                ticket = json.loads(self.demo_ticket.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                ticket = {}
            demo_requirement = str(ticket.get("requirement") or ticket.get("title") or "")
        return {
            "title": self.title,
            "repo_root": str(self.source_repo) if self.source_repo else "",
            "max_rounds": self.max_rounds,
            "stage": self.stage,
            "developer": "DSH SDK 会话",
            "model": f"{self.provider} / {self.model}",
            "demo_available": bool(self.demo_ticket and self.demo_ticket.is_file()),
            "demo_requirement": demo_requirement,
            "hint": "开发由 Supervisor 按复杂度拆给多个 DSH 原生子 Agent，汇总后再跑评审/测试；"
                    "在隔离副本里进行，通过后生成可下载 zip（app/ 为完整仓库）。"
                    "不会自动部署线上；exe/APK 需要目标仓库自己的构建工具链。",
        }

    def summaries(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            rows = sorted(self._runs.values(),
                          key=lambda r: str(r.get("started_at") or ""), reverse=True)
            picked = rows[:max(1, min(int(limit or 30), 100))]
            return [{
                "id": r.get("id"), "requirement": r.get("requirement"),
                "status": r.get("status"), "phase": r.get("phase"),
                "current_round": r.get("current_round") or 0,
                "max_rounds": r.get("max_rounds"),
                "started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
                "elapsed_s": r.get("elapsed_s"), "error": r.get("error"),
                "demo": bool(r.get("demo")),
                "round_count": len(r.get("rounds") or []),
                "published": bool((r.get("release") or {}).get("ok")),
            } for r in picked]

    def run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self._runs.get(str(run_id))
            return self._json_safe(run) if isinstance(run, dict) else None

    def _load_demo_ticket(self) -> Dict[str, Any]:
        if not self.demo_ticket or not self.demo_ticket.is_file():
            return {"ok": False, "error": "示例补丁文件不存在：" + str(self.demo_ticket)}
        try:
            ticket = json.loads(self.demo_ticket.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"示例补丁不是合法 JSON：{exc}"}
        edits = ticket.get("edits") if isinstance(ticket, dict) else None
        if not isinstance(edits, list) or not edits:
            return {"ok": False, "error": "示例补丁里没有 edits"}
        return {"ok": True, "ticket": ticket, "edits": edits}

    def _repo_path_allowed(self, resolved: Path) -> bool:
        for root in self._allowed_repo_roots:
            if resolved == root or root in resolved.parents:
                return True
        return False

    def _resolve_repo_input(self, raw: Any) -> tuple[Optional[Path], str]:
        """把 repo_root 输入解析成受信任目录：不允许越出允许根或符号链接逃逸。"""
        text = str(raw or "").strip()
        if not text:
            if self.source_repo is None:
                return None, "未配置仓库目录"
            try:
                resolved = self.source_repo.expanduser().resolve(strict=True)
            except OSError:
                return None, f"仓库目录不存在：{self.source_repo}"
            if not resolved.is_dir():
                return None, f"仓库目录不存在：{self.source_repo}"
            if not self._repo_path_allowed(resolved):
                return None, f"仓库路径不在允许根内：{self.source_repo}"
            return resolved, ""
        p = Path(text).expanduser()
        candidates = [p] if p.is_absolute() else [base / p for base in self._bases]
        existing: List[Path] = []
        for cand in candidates:
            try:
                if cand.exists():
                    resolved = cand.resolve(strict=True)
                    if resolved.is_dir():
                        existing.append(resolved)
            except OSError:
                continue
        if not existing:
            return None, f"仓库目录不存在：{text}"
        for resolved in existing:
            if self._repo_path_allowed(resolved):
                return resolved, ""
        return None, f"仓库路径不在允许根内：{text}（允许根：{self._allowed_repo_roots}）"

    def preflight(self, requirement: str = "", repo_root: str = "",
                  *, include_dsh: bool = True) -> Dict[str, Any]:
        src, err = self._resolve_repo_input(repo_root)
        if err or src is None:
            return {"ok": False, "error": err or "仓库目录不存在", "tools": [],
                    "missing": []}
        return SD_TOOLS.analyze(str(src), str(requirement or ""),
                                include_dsh=include_dsh)

    def install(self, tool_ids, requirement: str = "",
                repo_root: str = "") -> Dict[str, Any]:
        pre = self.preflight(requirement, repo_root)
        if pre.get("error"):
            return pre
        res = SD_TOOLS.install_tools(tool_ids or [], pre)
        refreshed = self.preflight(requirement, repo_root)
        return {"ok": bool(res.get("ok")), "results": res.get("results") or [],
                "preflight": refreshed,
                "error": "" if res.get("ok") else "部分工具没有安装成功"}

    def start(self, requirement: str, *, repo_root: str = "", max_rounds: Any = None,
              demo: bool = False, accept_missing: bool = False) -> Dict[str, Any]:
        demo = bool(demo)
        ticket_id = "demo"
        edits = None
        if demo:
            loaded = self._load_demo_ticket()
            if not loaded.get("ok"):
                return loaded
            ticket = loaded.get("ticket") or {}
            edits = loaded.get("edits") or []
            ticket_id = str(ticket.get("ticket_id") or ticket.get("id") or "demo")
            requirement = str(requirement or "").strip() or str(
                ticket.get("requirement") or ticket.get("title") or "").strip()
        requirement = str(requirement or "").strip()
        if not requirement:
            return {"ok": False, "code": "bad_request", "error": "请先写开发需求"}
        src, repo_err = self._resolve_repo_input(repo_root)
        if repo_err or src is None:
            return {"ok": False, "code": "repo_invalid",
                    "error": repo_err or "仓库目录不存在"}
        pre = self.preflight(requirement, str(src), include_dsh=not demo)
        if pre.get("error"):
            return {"ok": False, "code": "preflight_error",
                    "error": str(pre.get("error")), "preflight": pre}
        missing_ids = list(pre.get("missing") or [])
        essential_missing = [m for m in missing_ids
                             if m in SD_TOOLS.ESSENTIAL_TOOLS]
        if essential_missing:
            return {"ok": False, "code": "preflight_missing",
                    "error": "必需工具缺失：" + "、".join(essential_missing)
                             + "；请先安装（不能跳过）",
                    "essential_missing": essential_missing, "preflight": pre}
        if missing_ids and not accept_missing:
            names = "、".join(m for m in pre.get("missing") or [])
            return {"ok": False, "code": "preflight_missing",
                    "error": f"缺少前置工具：{names}；先安装，或明确选择跳过",
                    "preflight": pre}
        rounds = self._int(max_rounds, self.max_rounds, SD.MIN_ROUNDS, SD.MAX_ROUNDS)
        run_id = "sd-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:4]
        initial = {
            "id": run_id, "ok": False, "status": "queued", "phase": "queued",
            "requirement": requirement, "source_repo": str(src.resolve()),
            "out_dir": str((self.work_root / run_id).resolve()),
            "max_rounds": rounds, "stage": self.stage, "rounds": [],
            "started_at": _utc_now(), "finished_at": "", "elapsed_s": 0,
            "developer_kind": "demo" if demo else "dsh",
            "session_id": "", "error": "", "release": {}, "current_round": 0,
            "demo": demo, "preflight": pre,
        }
        self.save(initial)
        thread = threading.Thread(
            target=self._worker, args=(run_id, requirement, str(src.resolve()), rounds,
                                       demo, edits, ticket_id),
            name=f"server-develop-{run_id}", daemon=True)
        thread.start()
        return {"ok": True, "run_id": run_id,
                "run": self.run(run_id) or initial}

    def _worker(self, run_id: str, requirement: str, source_repo: str,
                max_rounds: int, demo: bool, edits: Any, ticket_id: str) -> None:
        def on_update(data: Dict[str, Any]) -> None:
            data = dict(data or {})
            data["id"] = run_id
            data["demo"] = demo
            self.save(self._json_safe(data))

        try:
            result = SD.run_server_develop(
                requirement=requirement, source_repo=source_repo,
                out_dir=str(self.work_root / run_id), max_rounds=max_rounds,
                stage=self.stage,
                demo_edits=edits if demo else None,
                ticket_id=ticket_id,
                developer_factory=None if demo else self.developer_factory,
                provider=self.provider, model=self.model,
                permission_mode=self.permission_mode, timeout_s=self.timeout_s,
                dsh_home=self.dsh_home, on_update=on_update)
            result = self._json_safe(result)
            result["id"] = run_id
            result["demo"] = demo
            self.save(result)
        except Exception as exc:  # noqa: BLE001 - 后台线程异常必须落到页面
            with self._lock:
                record = dict(self._runs.get(run_id) or {
                    "id": run_id, "requirement": requirement, "source_repo": source_repo,
                    "rounds": [], "started_at": _utc_now(), "demo": demo,
                })
            record.update({
                "status": "error", "phase": "error", "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "finished_at": _utc_now(),
            })
            self.save(record)


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def render_server_develop_html(*, config: Dict[str, Any], token: Optional[str] = None,
                               base_path: str = "", title: str = TITLE) -> str:
    base = str(base_path or "").rstrip("/")
    token_q = f"&token={_esc(token)}" if token else ""
    back = f"{base}/?{('token=' + _esc(token)) if token else ''}"
    embedded = json.dumps(config or {}, ensure_ascii=False).replace("</", "<\\/")
    extra_script = r'''
let currentPreflight = null;
let pendingStart = null;

function gatherStart(demo) {
  const msg = document.getElementById("startMsg");
  const reqEl = document.getElementById("requirement");
  let requirement = (reqEl.value || "").trim();
  if (demo && !requirement && CONFIG.demo_requirement) {
    requirement = CONFIG.demo_requirement;
    reqEl.value = requirement;
  }
  if (!requirement) { msg.textContent = "请先写开发需求"; return null; }
  return {
    requirement: requirement,
    repo_root: (document.getElementById("repoRoot").value || "").trim(),
    max_rounds: Number(document.getElementById("maxRounds").value || CONFIG.max_rounds || 3),
    demo: !!demo,
  };
}

async function beginStart(demo) {
  const payload = gatherStart(demo);
  if (!payload) return;
  await submitStart(payload, false);
}

async function submitStart(payload, acceptMissing) {
  const msg = document.getElementById("startMsg");
  const buttons = document.querySelectorAll("button");
  buttons.forEach((b) => { b.disabled = true; });
  msg.textContent = payload.demo ? "正在准备示例运行…" : "正在检查环境/启动 DSH 开发会话…";
  try {
    const body = Object.assign({}, payload, { accept_missing: !!acceptMissing });
    const data = await postJson("/api/server-develop/start", body);
    if (data.ok) {
      msg.textContent = "已开始：" + (data.run_id || "");
      pendingStart = null;
      renderPreflight();
      selectedId = data.run_id;
      await refresh(true);
      return;
    }
    if (data.code === "preflight_missing") {
      pendingStart = payload;
      currentPreflight = data.preflight || currentPreflight;
      renderPreflight();
      const em = (data.preflight || {}).essential_missing || data.essential_missing || [];
      msg.textContent = em.length
        ? "必需工具缺失：" + em.join("、") + "；请先安装，不能跳过。"
        : "缺少前置工具：请先安装，或点击“仍然开始”（只交付源码 zip）。";
      return;
    }
    msg.textContent = "启动失败：" + (data.error || JSON.stringify(data));
  } catch (e) {
    msg.textContent = "启动失败：" + String(e);
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
  }
}

async function continueStart() {
  if (!pendingStart) return;
  await submitStart(Object.assign({}, pendingStart), true);
}

function cancelPending() {
  pendingStart = null;
  document.getElementById("startMsg").textContent = "已取消启动。";
  renderPreflight();
}

function renderPreflight() {
  const body = document.getElementById("preflightBody");
  const badge = document.getElementById("preflightBadge");
  const out = document.getElementById("preflightOutput");
  const p = currentPreflight;
  if (!p) {
    body.innerHTML = '<span class="muted">还没有检查。</span>';
    badge.textContent = "未检查"; badge.className = "badge";
    return;
  }
  if (p.error) {
    body.innerHTML = `<div class="bad">${esc(p.error)}</div>`;
    badge.textContent = "错误"; badge.className = "badge bad";
    return;
  }
  const tools = p.tools || [];
  const missing = p.missing || [];
  const essentialMissing = p.essential_missing || tools
    .filter((t) => t.essential && !t.found).map((t) => t.id);
  const summary = p.summary || {};
  const targets = (p.targets || []).join("、") || "-";
  badge.textContent = missing.length ? `缺 ${missing.length} 项` : "环境满足";
  badge.className = "badge " + (missing.length ? "warn" : "ok");
  const rows = tools.map((t) => `<tr>
    <td><b>${esc(t.title)}</b>${t.essential ? ' <span class="badge">必需</span>' : ''}<div class="muted mono">${esc(t.id)}</div></td>
    <td>${esc(t.why || "")}</td>
    <td><span class="badge ${t.found ? "ok" : "bad"}">${t.found ? "已安装" : "缺失"}</span></td>
    <td class="mono">${esc(t.version || "")}${t.path ? `<div class="muted">${esc(t.path)}</div>` : ""}</td>
    <td>${t.found ? "" : `<code>${esc(t.install_hint || "")}</code>${t.auto_install ? '<div class="hint">可由页面自动安装</div>' : ''}`}</td>
  </tr>`).join("");
  const auto = (p.auto_installable || []).length;
  const actions = [];
  if (auto) actions.push(`<button class="primary" onclick="installMissing()">安装可自动安装的缺失项（${auto}）</button>`);
  if (pendingStart) {
    if (essentialMissing.length === 0) {
      actions.push(`<button id="continueBtn" onclick="continueStart()">仍然开始（跳过缺失，只出源码 zip）</button>`);
    }
    actions.push(`<button onclick="cancelPending()">取消</button>`);
  }
  body.innerHTML = `<div class="kv">
      <span class="muted">平台</span><span>${esc((p.platform || {}).system || "")} ${esc((p.platform || {}).release || "")} · Python ${esc((p.platform || {}).python || "")}</span>
      <span class="muted">根据需求/仓库推断</span><span>${esc(targets)}</span>
      <span class="muted">结果</span><span>${esc(summary.found || 0)}/${esc(summary.required || tools.length)} 项可用${missing.length ? "，缺：" + esc(missing.join("、")) + (essentialMissing.length ? "（必需项不能跳过）" : "") : ""}</span>
    </div>
    <div style="overflow:auto"><table><thead><tr><th>工具</th><th>为什么</th><th>状态</th><th>版本 / 路径</th><th>安装提示</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${actions.length ? `<div class="row">${actions.join(" ")}</div>` : ""}`;
  if (!pendingStart) out.style.display = "none";
}

async function checkPreflight() {
  const body = document.getElementById("preflightBody");
  body.textContent = "检查中…";
  try {
    const data = await postJson("/api/server-develop/preflight", {
      requirement: (document.getElementById("requirement").value || "").trim(),
      repo_root: (document.getElementById("repoRoot").value || "").trim(),
    });
    currentPreflight = data;
    renderPreflight();
  } catch (e) {
    currentPreflight = { error: String(e), tools: [], missing: [] };
    renderPreflight();
  }
}

async function installMissing() {
  if (!currentPreflight) return;
  const ids = currentPreflight.auto_installable || [];
  if (!ids.length) {
    document.getElementById("startMsg").textContent = "没有可自动安装的缺失项";
    return;
  }
  const out = document.getElementById("preflightOutput");
  const msg = document.getElementById("startMsg");
  out.style.display = "block";
  out.textContent = "正在安装：" + ids.join(", ") + "…";
  msg.textContent = "安装中，可能需要一些时间…";
  const buttons = document.querySelectorAll("button");
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const data = await postJson("/api/server-develop/install", {
      tool_ids: ids,
      requirement: (document.getElementById("requirement").value || "").trim(),
      repo_root: (document.getElementById("repoRoot").value || "").trim(),
    });
    currentPreflight = data.preflight || currentPreflight;
    renderPreflight();
    const lines = (data.results || []).map((r) => {
      const head = r.id + ": " + (r.ok ? "OK" : "失败");
      const err = r.error ? " - " + r.error : "";
      const tail = r.output ? "\n" + r.output : "";
      return head + err + tail;
    });
    out.style.display = "block";
    out.textContent = lines.join("\n") || data.error || "安装结束";
    msg.textContent = (data.ok ? "安装完成" : "安装未全部成功") + "，请查看前置检查结果。";
    const missing = (currentPreflight && currentPreflight.missing) || [];
    if (pendingStart && missing.length === 0) {
      await submitStart(pendingStart, false);
    }
  } catch (e) {
    out.style.display = "block";
    out.textContent = "安装失败：" + String(e);
    msg.textContent = "安装失败";
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
  }
}

function renderCallGraph(graph) {
  graph = graph || {};
  const nodes = graph.nodes || [];
  if (!nodes.length) return '<div class="muted">暂无调用图</div>';
  const edges = graph.edges || [];
  const levels = {};
  nodes.forEach((n) => {
    const lvl = Number(n.level || 0);
    (levels[lvl] = levels[lvl] || []).push(n);
  });
  const levelKeys = Object.keys(levels).map(Number).sort((a, b) => a - b);
  const NW = 210, NH = 58, GX = 64, GY = 18, PAD = 16;
  const maxCol = Math.max.apply(null, levelKeys.map((k) => levels[k].length).concat([1]));
  const width = PAD * 2 + levelKeys.length * NW
    + Math.max(0, levelKeys.length - 1) * GX;
  const height = PAD * 2 + maxCol * NH + Math.max(0, maxCol - 1) * GY;
  const pos = {};
  levelKeys.forEach((lvl, ci) => {
    levels[lvl].forEach((n, ri) => {
      pos[n.id] = { x: PAD + ci * (NW + GX), y: PAD + ri * (NH + GY) };
    });
  });
  const style = {
    ok: ["#dcfce7", "#16a34a"],
    fail: ["#fee2e2", "#dc2626"],
    warn: ["#fef3c7", "#d97706"],
    running: ["#dbeafe", "#2563eb"],
    unknown: ["#f1f5f9", "#94a3b8"],
  };
  let svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img">`;
  svg += '<defs><marker id="dagArrow" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto"><path d="M0,0 L7,3 L0,6 Z" fill="#94a3b8"/></marker></defs>';
  edges.forEach((e) => {
    const a = pos[e.from], b = pos[e.to];
    if (!a || !b) return;
    const x1 = a.x + NW / 2, y1 = a.y + NH;
    const x2 = b.x + NW / 2, y2 = b.y;
    const midY = y1 + Math.max(8, (y2 - y1) / 2);
    svg += `<path d="M ${x1} ${y1} V ${midY} H ${x2} V ${y2 - 2}" fill="none" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#dagArrow)"><title>${esc(e.label || "")}</title></path>`;
  });
  nodes.forEach((n) => {
    const p = pos[n.id];
    if (!p) return;
    const colors = style[n.state] || style.unknown;
    const label = String(n.label || n.id);
    const text = label.length > 26 ? label.slice(0, 25) + "…" : label;
    svg += `<g><title>${esc((n.kind || "") + " " + (n.detail || ""))}</title>`;
    svg += `<rect x="${p.x}" y="${p.y}" width="${NW}" height="${NH}" rx="8" fill="${colors[0]}" stroke="${colors[1]}" stroke-width="1.5"/>`;
    svg += `<text x="${p.x + 10}" y="${p.y + 22}" font-size="12" fill="#0f172a">${esc(text)}</text>`;
    svg += `<text x="${p.x + 10}" y="${p.y + 40}" font-size="10.5" fill="#475569">${esc((n.kind || "") + (n.action ? " · " + n.action : ""))}</text>`;
    svg += '</g>';
  });
  svg += '</svg>';
  return svg;
}

function renderAgentDetails(graph) {
  const nodes = ((graph || {}).nodes || []).filter(
    (n) => n.kind === "developer" || n.kind === "subagent");
  if (!nodes.length) return "";
  const rows = nodes.map((n) => {
    const cls = n.state === "ok" ? "ok" : (n.state === "fail" ? "bad" : "warn");
    const stateText = n.state === "ok" ? "完成" : (n.state === "fail" ? "失败"
      : (n.state === "running" ? "进行中" : "未知"));
    return `<tr><td>${esc(n.label || n.id)}</td>
      <td><span class="badge ${cls}">${esc(stateText)}</span></td>
      <td>${esc(n.detail || "")}</td></tr>`;
  }).join("");
  return `<details style="margin-top:6px"><summary>开发子 Agent 明细（${nodes.length}）</summary>
    <div style="overflow:auto"><table><thead><tr><th>子 Agent</th><th>状态</th>
    <th>完成总结</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
}
'''
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)} · 园区管理台</title>
<style>
:root {{ color-scheme: light dark; --bg:#f6f7f9; --fg:#1b1c1f; --card:#fff; --line:#8883;
         --muted:#6a6b70; --green:#1a7f37; --red:#b42318; --amber:#9a6700; --blue:#0b6bcb; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#141416; --fg:#e9e9ec; --card:#1d1d21; --muted:#9a9aa2; --line:#5554;
           --green:#4ac26b; --red:#ff6b6b; --amber:#e3b341; --blue:#79a8ff; }}
}}
body {{ font:14px/1.55 -apple-system,"Segoe UI","Noto Sans SC",sans-serif; margin:0;
        padding:18px 22px 70px; background:var(--bg); color:var(--fg); }}
h1 {{ font-size:21px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:0 0 6px; }}
h3 {{ font-size:13.5px; margin:12px 0 4px; }}
a {{ color:var(--blue); text-decoration:none; }}
.top {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:6px; }}
.navlink {{ border:1px solid var(--line); border-radius:999px; padding:2px 9px; font-size:12px; }}
.muted {{ color:var(--muted); }} .warn {{ color:var(--amber); }} .bad {{ color:var(--red); }}
.ok {{ color:var(--green); }}
.badge {{ font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--line);
          color:var(--muted); white-space:nowrap; }}
.badge.ok {{ color:var(--green); border-color:var(--green); }}
.badge.bad {{ color:var(--red); border-color:var(--red); }}
.badge.warn {{ color:var(--amber); border-color:var(--amber); }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
         padding:12px 14px; margin:12px 0; }}
.layout {{ display:grid; grid-template-columns:minmax(220px, 1fr) minmax(0, 3fr); gap:12px; align-items:start; }}
@media (max-width: 860px) {{ .layout {{ grid-template-columns:1fr; }} }}
textarea, input[type=text], input[type=number] {{ width:100%; box-sizing:border-box; font:inherit;
  padding:7px 8px; border:1px solid var(--line); border-radius:8px; background:var(--card); color:var(--fg); }}
textarea {{ min-height:110px; resize:vertical; }}
.row {{ display:flex; gap:8px; flex-wrap:wrap; align-items:flex-end; margin-top:8px; }}
.row label {{ display:flex; flex-direction:column; gap:3px; font-size:12px; color:var(--muted); }}
.row label.grow {{ flex:1; min-width:220px; }}
button {{ font:inherit; border:1px solid var(--line); border-radius:7px; padding:5px 11px;
          background:var(--card); color:var(--fg); cursor:pointer; }}
button:hover {{ border-color:var(--blue); }}
button.primary {{ background:var(--blue); color:#fff; border-color:var(--blue); }}
button:disabled {{ opacity:.55; cursor:default; }}
.dlink {{ display:inline-block; margin:4px 0; padding:7px 13px; border-radius:8px;
          background:var(--blue); color:#fff; font-weight:600; }}
.dlink:hover {{ filter:brightness(1.08); }}
table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
th, td {{ text-align:left; padding:5px 7px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ color:var(--muted); font-size:11.5px; }}
code, .mono {{ font-family:ui-monospace,Menlo,monospace; font-size:12px; }}
pre {{ margin:8px 0 0; padding:9px; border:1px solid var(--line); border-radius:8px;
       overflow:auto; white-space:pre-wrap; font-size:12px; max-height:320px; }}
.runlist {{ display:flex; flex-direction:column; gap:6px; }}
.runitem {{ border:1px solid var(--line); border-radius:8px; padding:7px 9px; cursor:pointer; }}
.runitem:hover {{ border-color:var(--blue); }}
.runitem.selected {{ border-color:var(--blue); box-shadow:0 0 0 1px var(--blue) inset; }}
.runitem .req {{ font-size:12.5px; overflow-wrap:anywhere; }}
.round {{ border:1px solid var(--line); border-radius:9px; padding:9px 11px; margin:9px 0; }}
.round.passed {{ border-color:var(--green); }}
.round.failed {{ border-color:var(--red); }}
.kv {{ display:grid; grid-template-columns:max-content 1fr; gap:2px 10px; font-size:12.5px; }}
.section {{ margin-top:8px; }}
.hint {{ font-size:12px; line-height:1.6; color:var(--muted); margin-top:6px; }}
.finding {{ padding:4px 0; border-bottom:1px dashed var(--line); }}
.finding:last-child {{ border-bottom:0; }}
</style></head>
<body>
<div class="top">
  <h1>Server Develop</h1>
  <span class="badge">Supervisor → 子 Agent 并行开发 → 汇总 → 评审/测试 → 发布</span>
  <span style="flex:1"></span>
  <a class="navlink" href="{back}">← 返回园区管理台</a>
  <button onclick="location.reload()">刷新</button>
</div>
<div class="muted">在输入框里写开发需求；DSH 开发经理（Supervisor）先按复杂度决定开 1–10 个
  <strong>原生 subagent 开发子 Agent</strong> 并行开发，再汇总结果。随后调用
  <code>code-review</code> 与 <code>test-gate</code>；有问题回传给同一个 Supervisor
  会话继续修，全部通过后生成可下载的发布压缩包。</div>
<div class="hint" id="cfgHint"></div>
<section class="card">
  <h2>新开发需求</h2>
  <textarea id="requirement" placeholder="例如：给玩家封禁接口加服务鉴权，并补上登出接口"></textarea>
  <div class="row">
    <label class="grow">目标仓库（会复制到隔离工作区）
      <input id="repoRoot" type="text" />
    </label>
    <label>最多轮次
      <input id="maxRounds" type="number" min="1" max="8" style="width:90px" />
    </label>
    <button class="primary" id="startBtn" onclick="startRun(false)">开始开发</button>
    <button id="demoBtn" onclick="startRun(true)">跑示例（离线补丁）</button>
    <button id="checkEnvBtn" onclick="checkPreflight()">检查环境</button>
  </div>
  <div id="startMsg" class="hint"></div>
</section>
<section class="card" id="preflightCard">
  <h2>前置检查 <span class="badge" id="preflightBadge">未检查</span></h2>
  <div class="hint">按需求与目标仓库判断需要哪些外部工具；缺少时会先提示安装，
    也可以明确选择跳过（只交付源码 zip）。</div>
  <div id="preflightBody" class="section muted">加载中…</div>
  <pre id="preflightOutput" style="display:none"></pre>
</section>
<div class="layout">
  <aside class="card">
    <h2>运行记录</h2>
    <div id="runList" class="runlist"><div class="muted">正在加载…</div></div>
  </aside>
  <main class="card" id="runDetail">
    <div class="muted">选择左侧一条记录查看开发、代码评审、测试与发布结果。</div>
  </main>
</div>
<script>
const CONFIG = {embedded};
const TOKEN = {json.dumps(token or "")};
const BASE = {json.dumps(base)};
let runs = [];
let selectedId = null;
let selectedRun = null;
let pollTimer = null;
const TIMEOUTS = new Set(["queued", "preparing", "running", "reworking",
                          "publishing"]);

function esc(value) {{
  return String(value === null || value === undefined ? "" : value)
    .replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
}}
function headers() {{
  const h = {{"Content-Type": "application/json"}};
  if (TOKEN) h["X-Panel-Token"] = TOKEN;
  return h;
}}
async function getJson(path) {{
  const r = await fetch((BASE || "") + path, {{headers: headers()}});
  const text = await r.text();
  try {{ return JSON.parse(text); }} catch (e) {{ return {{ok: false, error: text}}; }}
}}
async function postJson(path, body) {{
  const r = await fetch((BASE || "") + path, {{method: "POST", headers: headers(), body: JSON.stringify(body || {{}})}});
  const text = await r.text();
  try {{ return JSON.parse(text); }} catch (e) {{ return {{ok: false, error: text}}; }}
}}
function statusLabel(status) {{
  return ({{queued:"排队", preparing:"准备仓库", running:"进行中", reworking:"打回修复",
           publishing:"生成发布包",
           published:"已发布", failed:"未通过", error:"失败", interrupted:"已中断"}})[status] || status || "-";
}}
function fmtBytes(n) {{
  n = Number(n || 0);
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(2) + " MB";
}}
function statusClass(status) {{
  if (status === "published") return "ok";
  if (status === "failed" || status === "error") return "bad";
  if (status === "reworking" || status === "publishing") return "warn";
  return "";
}}
function renderList() {{
  const box = document.getElementById("runList");
  if (!runs.length) {{ box.innerHTML = '<div class="muted">还没有运行记录。</div>'; return; }}
  box.innerHTML = runs.map((r) => {{
    const cls = r.id === selectedId ? "runitem selected" : "runitem";
    return `<div class="${{cls}}" onclick="selectRun('${{esc(r.id)}}')">
      <div class="req">${{esc(r.requirement || "(无需求)")}}</div>
      <div class="hint"><span class="badge ${{statusClass(r.status)}}">${{esc(statusLabel(r.status))}}</span>
        ${{r.max_rounds ? " · 轮次 " + esc(r.current_round || 0) + "/" + esc(r.max_rounds) : ""}}
        ${{r.demo ? " · 示例补丁" : ""}}</div>
    </div>`;
  }}).join("");
}}
function findingRows(findings) {{
  if (!findings || !findings.length) return '<div class="muted">没有评审发现。</div>';
  return findings.map((f) => `<div class="finding">
    <span class="badge ${{f.severity === "error" ? "bad" : (f.severity === "warn" ? "warn" : "")}}">${{esc(f.severity || "-")}}</span>
    <code>${{esc(f.code || f.rule || f.id || "finding")}}</code>
    <span class="mono">${{esc(f.path || "")}}${{f.start_line || f.line ? ":" + esc(f.start_line || f.line) : ""}}</span>
    <div>${{esc(f.message || "")}}</div>
  </div>`).join("");
}}
function testBlock(t) {{
  t = t || {{}};
  const failures = (t.failures || []).map((f) => `<li><code>${{esc(f.test || f.name || "test")}}</code> ${{esc(f.reason || "")}}</li>`).join("");
  return `<div class="section">
    <span class="badge ${{t.ok ? "ok" : "bad"}}">${{esc(t.verdict || "未运行")}}</span>
    <span class="muted"> ${{esc(t.passed || 0)}} passed / ${{esc(t.failed || 0)}} failed / ${{esc(t.errors || 0)}} errors · ${{esc(t.shards || 0)}} 片</span>
    ${{failures ? "<ul>" + failures + "</ul>" : ""}}
    ${{t.markdown ? `<details><summary>测试报告</summary><pre>${{esc(t.markdown)}}</pre></details>` : ""}}
  </div>`;
}}
function reviewBlock(v) {{
  v = v || {{}};
  const counts = v.counts || {{}};
  return `<div class="section">
    <span class="badge ${{v.ok ? "ok" : "bad"}}">${{esc(v.verdict || "未运行")}}</span>
    <span class="muted"> error ${{esc(counts.error || 0)}} / warn ${{esc(counts.warn || 0)}} / info ${{esc(counts.info || 0)}} · 共 ${{esc(v.total_findings || (v.findings || []).length || 0)}} 条</span>
    ${{v.error ? `<div class="bad">${{esc(v.error)}}</div>` : ""}}
    <div>${{findingRows(v.findings || [])}}</div>
  </div>`;
}}
function renderRun() {{
  const box = document.getElementById("runDetail");
  const run = selectedRun;
  if (!run) {{ box.innerHTML = '<div class="muted">选择左侧一条记录查看详情。</div>'; return; }}
  const rounds = (run.rounds || []).map((r) => {{
    const dev = r.dev || {{}};
    const directAgents = Number(dev.direct_developer_agents || 0);
    const changed = (dev.changed_files || []).map((f) => `<code>${{esc(f.path)}}</code>`).join(" ") || "-";
    return `<div class="round ${{r.passed ? "passed" : "failed"}}">
      <h3>第 ${{esc(r.round)}} 轮
        <span class="badge ${{r.passed ? "ok" : "bad"}}">${{r.passed ? "通过" : esc(r.decision || "未通过")}}</span>
        ${{directAgents ? `<span class="badge">开发子 Agent ${{esc(directAgents)}}</span>` : ""}}
      </h3>
      <div class="kv">
        <span class="muted">开发</span><span>${{esc(dev.summary || dev.error || "-")}}</span>
        <span class="muted">改动文件</span><span>${{changed}}</span>
      </div>
      ${{dev.error ? `<div class="bad">${{esc(dev.error)}}</div>` : ""}}
      <div class="section"><b>代码评审</b>${{reviewBlock(r.review || {{}})}}</div>
      <div class="section"><b>发布前测试</b>${{testBlock(r.test || {{}})}}</div>
      ${{r.feedback ? `<details><summary>回传 harness 的打回意见</summary><pre>${{esc(r.feedback)}}</pre></details>` : ""}}
    </div>`;
  }}).join("");
  const release = run.release || {{}};
  const tokenQuery = TOKEN ? "?token=" + encodeURIComponent(TOKEN) : "";
  const downloadUrl = (BASE || "") + "/api/server-develop/download/"
    + encodeURIComponent(run.id) + tokenQuery;
  const archiveHtml = release.archive
    ? `<div class="section">
         <a class="dlink" href="${{downloadUrl}}">⬇ 下载压缩包（${{esc(release.archive_name || "zip")}}）</a>
         <div class="hint">${{esc(fmtBytes(release.archive_bytes))}} · 包含 app/ 完整仓库 + 补丁 + 报告 + 测试证据；解压即可使用。</div>
         <div class="hint mono">sha256: ${{esc(release.archive_sha256 || "")}}</div>
       </div>`
    : `<div class="hint">这次运行是旧版本产物，没有压缩包；用新版重新跑一次会生成可下载的 zip。</div>`;
  const releaseHtml = release.ok ? `<section class="section">
      <h2>发布包</h2>
      ${{archiveHtml}}
      <div class="kv">
        <span class="muted">目录</span><span class="mono">${{esc(release.path || "")}}</span>
        <span class="muted">补丁</span><span class="mono">${{esc(release.patch || "")}}</span>
        <span class="muted">压缩包</span><span class="mono">${{esc(release.archive || "")}}</span>
        <span class="muted">报告</span><span class="mono">${{esc(release.report || "")}}</span>
      </div>
      <details><summary>发布报告</summary><pre>${{esc(release.report_markdown || "")}}</pre></details>
    </section>` : "";
  box.innerHTML = `<div class="top">
      <h2 style="flex:1">${{esc(run.requirement || "(无需求)")}}</h2>
      <span class="badge ${{statusClass(run.status)}}">${{esc(statusLabel(run.status))}}</span>
    </div>
    <div class="kv">
      <span class="muted">来源仓库</span><span class="mono">${{esc(run.source_repo || "")}}</span>
      <span class="muted">开发方式</span><span>${{esc(run.developer_kind || "")}}${{run.demo ? "（示例补丁）" : "（Supervisor 会话 + 原生 subagent）"}}</span>
      <span class="muted">DSH 会话</span><span class="mono">${{esc(run.session_id || "-")}}</span>
      <span class="muted">轮次</span><span>${{esc(run.current_round || (run.rounds || []).length || 0)}} / ${{esc(run.max_rounds || "")}}</span>
      <span class="muted">阶段</span><span>${{esc(run.phase || "-")}}</span>
    </div>
    ${{run.call_graph ? `<section class="section">
      <h2>DAG 调用图
        <span class="badge">Supervisor → 开发子 Agent → 汇总 → 评审/测试</span>
        <span class="badge ok">开发子 Agent ${{esc(run.call_graph.developer_agents || 0)}}</span>
      </h2>
      <div style="overflow:auto;border:1px solid var(--line);border-radius:8px;padding:6px;background:var(--card)">
        ${{renderCallGraph(run.call_graph)}}
      </div>
      ${{renderAgentDetails(run.call_graph)}}
    </section>` : ""}}
    ${{run.error ? `<div class="bad">${{esc(run.error)}}</div>` : ""}}
    ${{rounds || '<div class="muted">还没有轮次结果。</div>'}}
    ${{releaseHtml}}
    <div class="hint">运行目录：<span class="mono">${{esc(run.out_dir || "")}}</span></div>`;
}}
async function refresh(force) {{
  const list = await getJson("/api/server-develop/runs?limit=30");
  if (list && list.ok) {{
    runs = list.runs || [];
    if (!selectedId || !runs.some((r) => r.id === selectedId)) {{
      selectedId = runs.length ? runs[0].id : null;
    }}
    renderList();
  }}
  if (selectedId) {{
    const d = await getJson("/api/server-develop/run/" + encodeURIComponent(selectedId));
    if (d && d.ok) {{ selectedRun = d.run; renderRun(); }}
  }} else {{
    selectedRun = null; renderRun();
  }}
  schedule(force);
}}
function schedule(force) {{
  if (pollTimer) clearTimeout(pollTimer);
  const active = runs.some((r) => TIMEOUTS.has(r.status));
  pollTimer = setTimeout(() => refresh(false), active ? 2000 : (force ? 5000 : 12000));
}}
async function selectRun(id) {{
  selectedId = id;
  renderList();
  const d = await getJson("/api/server-develop/run/" + encodeURIComponent(id));
  if (d && d.ok) {{ selectedRun = d.run; renderRun(); }}
}}
async function startRun(demo) {{
  await beginStart(demo);
}}
{extra_script}
function fillConfig() {{
  const cfg = CONFIG || {{}};
  document.getElementById("repoRoot").value = cfg.repo_root || "";
  document.getElementById("maxRounds").value = cfg.max_rounds || 3;
  document.getElementById("cfgHint").textContent =
    (cfg.hint || "") + " 开发模型：" + (cfg.model || "-");
  if (!cfg.demo_available) document.getElementById("demoBtn").style.display = "none";
  if (cfg.demo_requirement) document.getElementById("requirement").placeholder =
    "例如：" + cfg.demo_requirement;
}}
fillConfig();
refresh(true);
checkPreflight();
</script>
</body></html>
"""


__all__ = ["ServerDevelopManager", "render_server_develop_html"]
