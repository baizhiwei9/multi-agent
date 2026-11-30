"""缓存往返：命中缓存时 `data` 不许丢。

复现过的缺陷（2026-11-29）：`skill_exec.run()` 在 `json.loads` **之前**写缓存，
于是缓存文件里没有 `data`；第二次同角色同日跑命中缓存 → 只拿到 `text`，
`data is None`。下游（风控席、报告拼装）因此静默丢结构化结果，看起来还“成功”。

这条测试锁死顺序：先解析、后缓存。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from examples.detective_panel import skill_exec  # noqa: E402


def _spec(text: str) -> dict:
    """用 printf 造确定性 stdout：shlex.split 后是 ['printf','%s',text]，无需 shell。"""
    return {"exec": {"cmd": "printf '%%s' '%s'" % text,
                     "timeout_s": 20, "max_output_chars": 4000}}


def test_cached_hit_keeps_data():
    role = "cache_probe_role"
    shutil.rmtree(skill_exec.ctx_root() / role, ignore_errors=True)
    payload = json.dumps({"ok": True, "action": "减仓", "n": 1}, ensure_ascii=False)
    spec = _spec(payload)

    first = skill_exec.run(role, "探针", spec, date="2026-11-29")
    assert first["ok"] is True, first.get("reason")
    assert first.get("data") == {"ok": True, "action": "减仓", "n": 1}

    second = skill_exec.run(role, "探针", spec, date="2026-11-29")
    assert second.get("cached") is True, "第二次应当命中缓存"
    assert second.get("data") == first.get("data"), "命中缓存时 data 丢了：缓存写入早于 JSON 解析"


def test_non_json_output_still_ok_without_data():
    role = "cache_probe_text"
    shutil.rmtree(skill_exec.ctx_root() / role, ignore_errors=True)
    spec = _spec("纯文本 不是 JSON")
    first = skill_exec.run(role, "探针", spec, date="2026-11-29")
    assert first["ok"] is True and first.get("data") is None
    second = skill_exec.run(role, "探针", spec, date="2026-11-29")
    assert second.get("cached") is True and second.get("data") is None