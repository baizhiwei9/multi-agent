"""code_review 组级并行：默认真多进程，结果与线程/串行一致。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations import code_review as cr  # noqa: E402


def _repo_with_groups(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    files = [
        "pkg/a.py",
        "server/b.py",
        "proto/c.proto",
        "ops/d.sh",
        "config/e.json",
    ]
    for rel in files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n" * 10, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    for rel in files:
        p = root / rel
        p.write_text("x = 1\n" * 9 + 'print("hi")\n', encoding="utf-8")
    return root


def test_default_uses_process_pool_and_matches_thread_and_serial(tmp_path):
    root = _repo_with_groups(tmp_path)
    base = {"repo_root": str(root), "mode": "workspace",
            "include_workspace": True, "concurrency": 4}

    default = cr.review(dict(base))
    threaded = cr.review({**base, "executor": "thread"})
    serial = cr.review({**base, "executor": "serial"})

    assert default["stats"]["groups"] >= 2, "测试需要多组才能验证并行"
    assert default["stats"]["group_executor"] == "process"
    assert default["stats"]["group_workers"] >= 2
    assert threaded["stats"]["group_executor"] == "thread"
    assert serial["stats"]["group_executor"] == "serial"
    # map 保序且检查纯函数：三种执行方式应得到完全相同的 findings
    assert default["findings"] == threaded["findings"] == serial["findings"]
    assert default["verdict"] == threaded["verdict"] == serial["verdict"]


def test_llm_review_callback_falls_back_to_threads(tmp_path):
    root = _repo_with_groups(tmp_path)
    calls = []

    def llm(group, diffs):
        calls.append(group["id"])
        return []

    out = cr.review({"repo_root": str(root), "mode": "workspace",
                     "include_workspace": True, "concurrency": 4,
                     "executor": "auto", "llm_review": llm})
    assert out["stats"]["groups"] >= 2
    # 回调不可跨进程 pickle，必须自动回落到线程池
    assert out["stats"]["group_executor"] == "thread"
    assert sorted(calls) == sorted(g["id"] for g in cr.plan_review(
        {"repo_root": str(root), "mode": "workspace",
         "include_workspace": True})["groups"])


def test_cli_accepts_executor_and_concurrency(tmp_path, capsys):
    root = _repo_with_groups(tmp_path)
    rc = cr._main(["--repo", str(root), "--mode", "workspace", "--json",
                   "--concurrency", "2", "--executor", "serial"])
    captured = capsys.readouterr().out
    assert rc in (0, 1)  # verdict fail -> 0 / suspect -> 1
    assert '"group_executor": "serial"' in captured
