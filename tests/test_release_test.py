"""发布前测试能力 + 触发阶段：plan 切片 / 空仓判定 / 阶段策略。"""
from __future__ import annotations

import json

from multi_agent.integrations import release_test as rt


def _repo(tmp_path, n=3):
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
