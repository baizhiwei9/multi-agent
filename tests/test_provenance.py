import json, os, subprocess
from multi_agent.frameworks.research.provenance import SourceRecord, check_source, find_tasks

def _repo(tmp_path, key="industry_rotation_dynamic", title="流形因子映射"):
    (tmp_path/"case"/"x").mkdir(parents=True)
    json.dump({"key": key, "title": title}, open(tmp_path/"case"/"x"/"task.json","w"))
    subprocess.run(["git","-C",str(tmp_path),"init","-q"])
    subprocess.run(["git","-C",str(tmp_path),"add","-A"])
    subprocess.run(["git","-C",str(tmp_path),"-c","user.email=a@b","-c","user.name=a","commit","-qm","x"])
    head=subprocess.run(["git","-C",str(tmp_path),"rev-parse","HEAD"],capture_output=True,text=True).stdout.strip()
    return head

def test_source_ok(tmp_path):
    head=_repo(tmp_path)
    rec=SourceRecord(str(tmp_path), head[:7], "industry_rotation_dynamic", "流形因子映射")
    rep=check_source(rec, expected_title=["流形", "因子"])
    assert rep["ok"], rep

def test_wrong_task_is_rejected(tmp_path):
    head=_repo(tmp_path)
    rec=SourceRecord(str(tmp_path), head[:7], "tda_spd", "流形旋转")
    rep=check_source(rec, expected_title=["流形", "因子"])
    codes={f["code"] for f in rep["findings"]}
    assert rep["ok"] is False
    assert "task_not_found" in codes

def test_title_mismatch_is_rejected(tmp_path):
    head=_repo(tmp_path, key="tda_spd", title="TDA-SPD 黎曼流形策略")
    rec=SourceRecord(str(tmp_path), head[:7], "tda_spd", "TDA-SPD 黎曼流形策略")
    rep=check_source(rec, expected_title=["因子映射"])
    assert any(f["code"]=="title_mismatch" for f in rep["findings"])

def test_old_snapshot_without_git_is_rejected(tmp_path):
    rec=SourceRecord(str(tmp_path), "abc", "x", "")
    rep=check_source(rec)
    codes={f["code"] for f in rep["findings"]}
    assert "not_a_repo" in codes and "no_task_json" in codes


def test_check_source_accepts_git_worktree_file(tmp_path):
    """git worktree 的 .git 是文件，不是目录，不能误判成非仓库。"""
    from multi_agent.frameworks.research.provenance import SourceRecord, check_source

    repo = tmp_path / "precious-task"
    case = repo / "case" / "industry_rotation_dynamic"
    case.mkdir(parents=True)
    (repo / ".git").write_text("gitdir: /tmp/real-repo/.git/worktrees/precious\n", encoding="utf-8")
    (case / "task.json").write_text(
        '{"key":"industry_rotation_dynamic","title":"流形因子映射"}',
        encoding="utf-8",
    )
    rec = SourceRecord(repo_path=str(repo), commit="abc1234",
                       task_key="industry_rotation_dynamic",
                       task_title="流形因子映射")
    rep = check_source(rec)
    assert not any(f["code"] == "not_a_repo" for f in rep["findings"])
    assert rep["ok"] is True
