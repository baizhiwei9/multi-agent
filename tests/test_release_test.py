"""发布前测试能力 + 触发阶段：plan 切片 / 空仓判定 / 阶段策略。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from multi_agent.integrations import release_test as rt


def _repo(tmp_path, n=3):
    tmp_path = Path(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (tmp_path / f"test_{i}.py").write_text(
            "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    return tmp_path


def test_plan_defaults_shards_by_stage(tmp_path):
    repo = _repo(tmp_path, n=8)
    pre = rt.plan({"repo_root": str(repo), "stage": "pre_push"})
    rel = rt.plan({"repo_root": str(repo), "stage": "release"})
    night = rt.plan({"repo_root": str(repo), "stage": "nightly"})
    assert pre["stage"] == "pre_push" and len(pre["shards"]) == 2
    assert len(rel["shards"]) == 4
    assert len(night["shards"]) == 8            # 8 个文件刚好撑满 nightly 的 8 片
    # 显式 shards 优先于阶段策略
    assert len(rt.plan({"repo_root": str(repo), "stage": "nightly", "shards": 2})["shards"]) == 2


def test_plan_rejects_unknown_stage(tmp_path):
    out = rt.plan({"repo_root": str(_repo(tmp_path)), "stage": "deploy"})
    assert out["ok"] is False and out["error"] == "unknown_stage:deploy"


def test_policy_table():
    out = rt.policy({})
    assert out["default"] == "release" and set(out["stages"]) == {"pre_push", "release", "nightly"}
    assert rt.policy({"stage": "pre_push"})["current"]["strict"] is False


def test_report_empty_is_warn_at_pre_push_but_fail_at_release(tmp_path):
    pre = rt.report({"shards": [], "out_dir": str(tmp_path / "pre"), "stage": "pre_push"})
    rel = rt.report({"shards": [], "out_dir": str(tmp_path / "rel"), "stage": "release"})
    assert pre["verdict"] == "empty" and pre["ok"] is True
    assert rel["verdict"] == "empty" and rel["ok"] is False
    summary = json.loads((tmp_path / "rel" / "release_test_summary.json").read_text("utf-8"))
    assert summary["verdict"] == "empty" and summary["stage"] == "release"


def test_plan_run_report_end_to_end(tmp_path):
    repo = _repo(tmp_path, n=2)
    plan = rt.plan({"repo_root": str(repo), "stage": "release"})
    shards = [rt.run_shard({"repo_root": str(repo), "files": s["files"],
                            "shard_id": s["id"], "timeout_s": 120})
              for s in plan["shards"]]
    out = rt.report({"repo": str(repo), "shards": shards, "tests_found": plan["tests"],
                     "out_dir": str(tmp_path / "report"), "stage": "release"})
    assert out["ok"] is True and out["verdict"] == "pass"
    assert out["passed"] == 2 and out["failed"] == 0
    assert out["stage"] == "release"
    assert (tmp_path / "report" / "release_test_report.md").exists()

def _rules(repo, data):
    (repo / rt.RULES_FILE).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return repo


def test_project_rules_override_stage_and_extend(tmp_path):
    """每个子项目自己的发布规则：片数、阶段、额外参数各不相同。"""
    repo = _repo(tmp_path, n=8)
    _rules(repo, {"patterns": ["test_*.py"], "extra_args": ["-x"],
                  "stages": {"release": {"shards": 6, "timeout_s": 1200,
                                         "note": "游戏服：回放/容量口径"},
                             "hotfix": {"shards": 1, "timeout_s": 120, "strict": True}}})
    plan = rt.plan({"repo_root": str(repo), "stage": "release"})
    assert len(plan["shards"]) == 6
    assert plan["policy"]["timeout_s"] == 1200
    assert plan["rules"]["extra_args"] == ["-x"]
    assert plan["rules"]["source"].endswith(rt.RULES_FILE)

    # 项目自定义阶段也能用；默认阶段名没被项目破坏
    hot = rt.plan({"repo_root": str(repo), "stage": "hotfix"})
    assert hot["stage"] == "hotfix" and len(hot["shards"]) == 1
    assert rt.plan({"repo_root": str(repo)})["stage"] == "release"

    pol = rt.policy({"repo_root": str(repo), "stage": "release"})
    assert pol["rules_source"].endswith(rt.RULES_FILE)
    assert pol["stages"]["hotfix"]["shards"] == 1


def test_project_rules_broken_fails_loud(tmp_path):
    repo = _repo(tmp_path, n=2)
    (repo / rt.RULES_FILE).write_text("{not json", encoding="utf-8")
    plan = rt.plan({"repo_root": str(repo)})
    assert plan["ok"] is False and rt.RULES_FILE in plan["error"]
    # 写坏规则不允许静默退回默认
    assert rt.policy({"repo_root": str(repo)})["ok"] is False


def test_find_tests_ignores_only_repo_relative_skip_dirs(tmp_path):
    repo = tmp_path / "build" / "repo"
    repo.mkdir(parents=True)
    (repo / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    assert rt.find_tests(repo) == ["test_ok.py"]
    (repo / "build").mkdir()
    (repo / "build" / "test_hidden.py").write_text(
        "def test_hidden():\n    assert True\n", encoding="utf-8")
    assert rt.find_tests(repo) == ["test_ok.py"]


def test_broken_rule_fields_fail_loud(tmp_path):
    repo = _repo(tmp_path, n=1)
    for bad in (
        {"patterns": "test_*.py"},
        {"extra_args": "-x"},
        {"stages": []},
        {"stages": {"release": {"shard": 2}}},
        {"stages": {"release": {"shards": 9}}},
    ):
        _rules(repo, bad)
        out = rt.plan({"repo_root": str(repo)})
        assert out["ok"] is False and rt.RULES_FILE in out["error"], bad


def test_run_shard_rejects_path_escape(tmp_path):
    repo = _repo(tmp_path, n=1)
    outside = tmp_path / "outside_test.py"
    outside.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    for bad in ("../outside_test.py", str(outside)):
        out = rt.run_shard({"repo_root": str(repo), "files": [bad]})
        assert out["ok"] is False and out["error"] == "path_outside_repo"


def test_report_rejects_missing_shards_and_malformed_receipts(tmp_path):
    repo = _repo(tmp_path, n=1)
    good = rt.run_shard({"repo_root": str(repo), "files": ["test_0.py"], "shard_id": "s1"})
    out = rt.report({"repo_root": str(repo), "shards": [good], "expected_shards": 2,
                     "out_dir": str(tmp_path / "r1"), "stage": "release"})
    assert out["ok"] is False and out["verdict"] == "fail"
    assert out["missing_shards"] == 1 and out["errors"] >= 1

    bad = rt.report({"repo_root": str(repo), "shards": [{"oops": 1}], "expected_shards": 1,
                     "out_dir": str(tmp_path / "r2"), "stage": "release"})
    assert bad["ok"] is False and bad["verdict"] == "fail"
    assert bad["invalid_shards"] == 1


def test_report_escapes_html_and_all_skipped_is_empty(tmp_path):
    repo = _repo(tmp_path, n=1)
    bad_shard = {
        "ok": False, "shard": "<script>x</script>", "files": ["test_0.py"],
        "passed": 0, "failed": 1, "errors": 0, "skipped": 0, "duration_s": 0.1,
        "failures": [{"kind": "ERROR", "test": "<img src=x onerror=1>",
                      "reason": "<b>bad</b>"}],
    }
    out = rt.report({"repo_root": str(repo), "shards": [bad_shard], "expected_shards": 1,
                     "out_dir": str(tmp_path / "esc"), "stage": "release"})
    html = (tmp_path / "esc" / "release_test_report.html").read_text(encoding="utf-8")
    assert "<script>" not in html and "<img" not in html
    assert "&lt;script&gt;" in html and "&lt;img" in html
    assert out["verdict"] == "fail"

    skipped = {
        "ok": True, "shard": "s1", "files": ["test_0.py"],
        "passed": 0, "failed": 0, "errors": 0, "skipped": 3, "duration_s": 0.1,
        "failures": [],
    }
    pre = rt.report({"repo_root": str(repo), "shards": [skipped], "expected_shards": 1,
                     "out_dir": str(tmp_path / "pre"), "stage": "pre_push"})
    rel = rt.report({"repo_root": str(repo), "shards": [skipped], "expected_shards": 1,
                     "out_dir": str(tmp_path / "rel"), "stage": "release"})
    assert pre["verdict"] == "empty" and pre["ok"] is True
    assert rel["verdict"] == "empty" and rel["ok"] is False


def test_cli_exit_codes_and_reports(tmp_path, capsys):
    repo = _repo(tmp_path / "repo", n=2)
    out_dir = tmp_path / "out"
    rc = rt._main(["--repo", str(repo), "--stage", "release",
                   "--out", str(out_dir), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "pass" and payload["passed"] == 2
    assert (out_dir / "release_test_report.md").exists()
    assert (out_dir / "release_test_report.html").exists()
    assert (out_dir / "release_test_summary.json").exists()

    empty = tmp_path / "empty"
    empty.mkdir()
    assert rt._main(["--repo", str(empty), "--stage", "release",
                     "--out", str(tmp_path / "empty-rel")]) == 1
    capsys.readouterr()
    assert rt._main(["--repo", str(empty), "--stage", "pre_push",
                     "--out", str(tmp_path / "empty-pre")]) == 0
    capsys.readouterr()

    broken = _repo(tmp_path / "broken", n=1)
    (broken / rt.RULES_FILE).write_text("{bad", encoding="utf-8")
    assert rt._main(["--repo", str(broken), "--stage", "release"]) == 2
    capsys.readouterr()


def _fake_shard(params, ctx=None):
    return {
        "ok": True, "shard": params.get("shard_id"), "files": params.get("files") or [],
        "passed": 1, "failed": 0, "errors": 0, "skipped": 0,
        "duration_s": 0.01, "failures": [],
    }


def test_cli_runs_shards_in_thread_pool_and_preserves_order(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path / "repo", n=4)
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def fake(params, ctx=None):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.12)
        with lock:
            state["active"] -= 1
        return _fake_shard(params, ctx)

    monkeypatch.setattr(rt, "run_shard", fake)
    rc = rt._main(["--repo", str(repo), "--stage", "release", "--concurrency", "4",
                   "--out", str(tmp_path / "out"), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["verdict"] == "pass" and payload["passed"] == 4
    assert state["peak"] >= 2, "默认应多线程并发跑片"

    # run_shards 直接验证 map 保序：输入顺序即返回顺序
    out = rt.run_shards({
        "repo_root": str(repo),
        "shards": [{"id": f"s{i}", "files": [f"test_{i}.py"]} for i in (1, 2, 3, 4)],
        "timeout_s": 10,
        "extra_args": [],
    }, concurrency=4)
    assert [r["shard"] for r in out] == ["s1", "s2", "s3", "s4"]


def test_cli_concurrency_one_stays_serial(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path / "repo", n=3)
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def fake(params, ctx=None):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return _fake_shard(params, ctx)

    monkeypatch.setattr(rt, "run_shard", fake)
    rc = rt._main(["--repo", str(repo), "--stage", "release", "--concurrency", "1",
                   "--out", str(tmp_path / "out"), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["passed"] == 3
    assert state["peak"] == 1
