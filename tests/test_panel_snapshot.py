"""静态快照：单文件、数据内联、只读桩、CLI 端到端。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from multi_agent.panel.snapshot import build_html, render_snapshot

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "config" / "profiles" / "debate_stock.yaml"


def test_build_html_inlines_data_and_readonly_stub():
    panel = {"profile": {"name": "t"}, "counts": {"agents": 2, "roles": 3},
             "roles": [], "agents": []}
    overview = {"ok": True, "modes": []}
    html = build_html(panel, overview, offline=True, when="2026-12-22 18:00")
    assert "window.__PANEL__" in html and "window.__OVERVIEW__" in html
    assert "静态快照（只读）" in html and "未连 Hub" in html
    assert "不能真的派活" in html
    assert "2026-12-22 18:00" in html


def test_build_html_escapes_script_close_tag():
    """描述里出现 </script> 不能把页面拆断。"""
    nasty = {"profile": {"name": "t"}, "counts": {}, "roles": [], "agents": [],
             "description": "x</script><script>alert(1)</script>"}
    html = build_html(nasty, {"ok": True}, offline=True, when="now")
    # 内联 JSON 里不能出现原始 </script>（否则内联脚本提前闭合）
    body = html.split("window.__PANEL__ = ", 1)[1].split(";\nwindow.__OVERVIEW__", 1)[0]
    assert "</script>" not in body
    assert "<\\/script>" in body


def test_build_html_replaces_wait_js_flag():
    """模板里的 __WAIT_JS_ALLOWED__ 必须被替换，否则快照脚本整段 ReferenceError。"""
    html = build_html({"profile": {"name": "t"}, "counts": {}, "roles": [],
                       "agents": []},
                      {"ok": True}, offline=True, when="now")
    assert "__WAIT_JS_ALLOWED__" not in html
    assert "const WAIT_JS_ALLOWED = false;" in html


def test_render_snapshot_writes_offline_file(tmp_path):
    out = tmp_path / "snap.html"
    res = render_snapshot(str(PROFILE), str(out), offline=True,
                          state_path=str(tmp_path / "state.json"))
    assert out.exists()
    assert res["bytes"] == out.stat().st_size > 20000
    assert res["counts"]["agents"] == 5 and res["counts"]["roles"] == 10
    html = out.read_text(encoding="utf-8")
    assert "投研侦探团" in html
    assert '"configured": false' in html or '"configured":false' in html


def test_render_snapshot_keeps_state_out_of_profile(tmp_path):
    """快照只在 out 写入，不在 profile 旁边留 state/overlay。"""
    out = tmp_path / "snap.html"
    render_snapshot(str(PROFILE), str(out), offline=True, state_path=str(tmp_path / "s.json"))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["snap.html"]


def test_cli_snapshot_end_to_end(tmp_path):
    out = tmp_path / "cli.html"
    proc = subprocess.run(
        [sys.executable, "-m", "multi_agent.cli", "panel",
         "--profile", str(PROFILE), "--snapshot", str(out), "--offline"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "快照已生成" in proc.stdout
    counts = json.loads(proc.stdout.strip().splitlines()[-1].replace("[panel] ", ""))
    assert counts["deployable_roles"] == 10
    assert out.exists() and out.stat().st_size > 20000
