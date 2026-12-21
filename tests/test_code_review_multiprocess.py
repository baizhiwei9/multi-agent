"""code_review 组级并行：auto 按规模选线程/进程，结果与串行一致，回调与 daemon 安全回落。"""
from __future__ import annotations

import multiprocessing as mp
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multi_agent.integrations import code_review as cr  # noqa: E402


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True)


def _repo(tmp_path: Path, files: list[str], new_lines: int) -> Path:
    """建仓：初始每文件 10 行，再改成 new_lines 行（含一行 print，产生 debug_print 发现）。"""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    for rel in files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n" * 10, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    for rel in files:
        p = root / rel
        p.write_text("x = 1\n" * (new_lines - 1) + 'print("hi")\n', encoding="utf-8")
    return root


def _small_repo(tmp_path: Path) -> Path:
    return _repo(tmp_path, ["pkg/a.py", "server/b.py", "proto/c.proto",
                            "ops/d.sh", "config/e.json"], 10)


def _large_repo(tmp_path: Path) -> Path:
    # 8 个单文件各自成组，每文件约 690 行新增 -> 组数与行数都越过进程池门槛
    return _repo(tmp_path, [f"mod{i}/f.py" for i in range(cr.PROCESS_MIN_GROUPS)], 700)


def _base(root: Path, **extra):
    return {"repo_root": str(root), "mode": "workspace",
            "include_workspace": True, "concurrency": 4, **extra}


def test_auto_uses_threads_for_small_changesets_and_matches_serial(tmp_path):
    root = _small_repo(tmp_path)
    base = _base(root)

    auto = cr.review(dict(base))
    threaded = cr.review({**base, "executor": "thread"})
    serial = cr.review({**base, "executor": "serial"})

    assert auto["stats"]["groups"] >= 2, "测试需要多组才能验证并行"
    assert auto["stats"]["group_executor"] == "thread"
    assert "较小" in auto["stats"]["executor_note"]
    assert threaded["stats"]["group_executor"] == "thread"
    assert serial["stats"]["group_executor"] == "serial"
    # map 保序且检查纯函数：三种执行方式应得到完全相同的 findings
    assert auto["findings"] == threaded["findings"] == serial["findings"]
    assert auto["verdict"] == threaded["verdict"] == serial["verdict"]


def test_auto_uses_process_pool_for_large_changesets(tmp_path):
    root = _large_repo(tmp_path)
    out = cr.review(_base(root))
    assert out["stats"]["groups"] >= cr.PROCESS_MIN_GROUPS
    assert out["stats"]["group_executor"] == "process"
    assert out["stats"]["executor_note"] == ""


def test_explicit_process_matches_serial(tmp_path):
    root = _small_repo(tmp_path)
    base = _base(root)
    proc = cr.review({**base, "executor": "process"})
    serial = cr.review({**base, "executor": "serial"})
    assert proc["stats"]["group_executor"] == "process"
    assert proc["findings"] == serial["findings"]


def test_llm_review_callback_falls_back_to_threads(tmp_path):
    root = _small_repo(tmp_path)
    calls = []

    def llm(group, diffs):
        calls.append(group["id"])
        return []

    out = cr.review(_base(root, executor="auto", llm_review=llm))
    assert out["stats"]["groups"] >= 2
    # 回调不可跨进程 pickle，必须自动回落到线程池
    assert out["stats"]["group_executor"] == "thread"
    assert sorted(calls) == sorted(g["id"] for g in cr.plan_review(
        {"repo_root": str(root), "mode": "workspace",
         "include_workspace": True})["groups"])


def test_explicit_process_with_llm_falls_back_and_says_why(tmp_path):
    root = _small_repo(tmp_path)
    out = cr.review(_base(root, executor="process", llm_review=lambda g, d: []))
    assert out["stats"]["group_executor"] == "thread"
    assert "pickle" in out["stats"]["executor_note"]


def test_daemonic_process_falls_back_to_threads(tmp_path):
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("需要 fork 才能构造 daemonic 子进程")
    root = _small_repo(tmp_path)
    ctx = mp.get_context("fork")
    q = ctx.Queue()

    def child():
        out = cr.review(_base(root, executor="process"))
        q.put((out["stats"]["group_executor"], out["stats"]["executor_note"]))

    p = ctx.Process(target=child)
    p.daemon = True
    p.start()
    p.join(60)
    assert p.exitcode == 0, "daemonic 进程内调用 review 不应抛 AssertionError"
    executor, note = q.get(timeout=10)
    assert executor == "thread"
    assert "daemonic" in note


def test_invalid_executor_warns_and_falls_back(tmp_path):
    root = _small_repo(tmp_path)
    with pytest.warns(RuntimeWarning, match="未知 executor"):
        out = cr.review(_base(root, executor="bogus"))
    assert out["stats"]["group_executor"] == "thread"


def test_cli_accepts_executor_and_concurrency(tmp_path, capsys):
    root = _small_repo(tmp_path)
    rc = cr._main(["--repo", str(root), "--mode", "workspace", "--json",
                   "--concurrency", "2", "--executor", "serial"])
    captured = capsys.readouterr().out
    assert rc in (0, 1)  # verdict fail -> 0 / suspect -> 1
    assert '"group_executor": "serial"' in captured

def test_process_start_method_default_is_spawn_and_matches_serial(tmp_path):
    root = _small_repo(tmp_path)
    base = _base(root)
    proc = cr.review({**base, "executor": "process"})
    serial = cr.review({**base, "executor": "serial"})
    assert proc["stats"]["group_executor"] == "process"
    assert proc["stats"]["process_start_method"] == "spawn"
    assert proc["findings"] == serial["findings"]


def test_process_start_method_explicit_fork_when_supported(tmp_path):
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("当前平台不支持 fork")
    root = _small_repo(tmp_path)
    base = _base(root)
    proc = cr.review({**base, "executor": "process", "start_method": "fork"})
    serial = cr.review({**base, "executor": "serial"})
    assert proc["stats"]["process_start_method"] == "fork"
    assert proc["findings"] == serial["findings"]


def test_invalid_start_method_warns_and_falls_back_to_spawn(tmp_path):
    root = _small_repo(tmp_path)
    with pytest.warns(RuntimeWarning, match="未知 start_method"):
        out = cr.review(_base(root, executor="process", start_method="bogus"))
    assert out["stats"]["process_start_method"] == "spawn"
    assert "start_method" in out["stats"]["executor_note"]


def test_cli_accepts_start_method(tmp_path, capsys):
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("当前平台不支持 fork")
    root = _small_repo(tmp_path)
    rc = cr._main(["--repo", str(root), "--mode", "workspace", "--json",
                   "--executor", "process", "--start-method", "fork"])
    captured = capsys.readouterr().out
    assert rc in (0, 1)
    assert '"process_start_method": "fork"' in captured
