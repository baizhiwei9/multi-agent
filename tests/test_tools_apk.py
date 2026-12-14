"""apk_build（APK/Android 开发）验收：自检、缺工具链、任务白名单、越界拒绝。

本机没有 gradle / adb，正好用来验证「缺就说缺」这条：不允许返回假成功，
也不允许把「退出码 0」当成功 —— 没有产物就是失败。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from multi_agent.integrations import tools_apk as A  # noqa: E402


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_ALLOW", str(tmp_path))
    root = tmp_path / "app"
    root.mkdir()
    return root


def _fake_gradlew(root: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    script = root / "gradlew"
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def test_check_给出工具链清单():
    out = A.check()
    assert "found" in out and "missing" in out
    assert "can_build" in out and "can_install" in out
    # 本机无 adb，必须出现在 missing 里而不是被忽略
    if not out["can_install"]:
        assert "adb" in out["missing"]


def test_没有_gradlew_就报_missing(project):
    out = A.run_action("build", {"project": str(project)})
    assert out["ok"] is False
    assert out.get("missing") == "gradlew"


def test_task_白名单_拒绝任意命令(project):
    _fake_gradlew(project)
    out = A.run_action("build",
                       {"project": str(project), "task": "rm -rf /"})
    assert out["ok"] is False and out.get("denied")
    assert "白名单" in out["reason"]


def test_退出码0但无产物判失败(project):
    _fake_gradlew(project)
    out = A.run_action("build",
                       {"project": str(project), "task": "assembleDebug"})
    assert out["ok"] is False
    assert out["error"] == "no_artifact_found"
    assert out["exit_code"] == 0


def test_有产物才算成功(project):
    _fake_gradlew(project)
    apk = project / "app" / "build" / "outputs" / "apk" / "debug"
    apk.mkdir(parents=True)
    (apk / "app-debug.apk").write_bytes(b"PK\x03\x04fake")
    out = A.run_action("build",
                       {"project": str(project), "task": "assembleDebug"})
    assert out["ok"] is True, out
    assert out["artifact_count"] == 1
    assert out["artifacts"][0]["flavor"] == "debug"


def test_项目目录越界被拒(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_ALLOW", str(tmp_path / "只许这里"))
    out = A.run_action("build", {"project": str(tmp_path)})
    assert out.get("denied")


def test_无_adb_时_install_不假成功(project):
    apk = project / "a.apk"
    apk.write_bytes(b"PK")
    out = A.run_action("install", {"apk": str(apk)})
    assert out["ok"] is False
    assert out.get("missing") == "adb" or out.get("denied")

# ── 构建参数/环境白名单：构建脚本不是任意执行入口
def test_extra_args_只收构建选项():
    ok = A._check_extra_args(["--offline", "--no-daemon", "--stacktrace",
                              "--console=plain", "--warning-mode=all",
                              "--max-workers=4", "-q"])
    assert ok == ["--offline", "--no-daemon", "--stacktrace",
                  "--console=plain", "--warning-mode=all", "--max-workers=4", "-q"]
    for bad in (["-p", "/tmp"], ["--project-dir=/tmp"], ["-I", "init.gradle"],
                ["--init-script=init.gradle"], ["--include-build", "/x"],
                ["-Dfoo=bar"], ["@args.txt"], ["--noxxx"], ["rm -rf /"]):
        with pytest.raises(A.Denied):
            A._check_extra_args(bad)


def test_env_只收_sdk_jdk_键():
    got = A._check_env_extra({"ANDROID_HOME": "/sdk", "ANDROID_SDK_ROOT": "/sdk2",
                              "JAVA_HOME": "/jdk"})
    assert got["ANDROID_HOME"] == "/sdk" and got["JAVA_HOME"] == "/jdk"
    for bad in ({"GRADLE_OPTS": "-x"}, {"JAVA_TOOL_OPTIONS": "-javaagent:x"},
                {"_JAVA_OPTIONS": "-x"}, {"PATH": "/bin"}):
        with pytest.raises(A.Denied):
            A._check_env_extra(bad)
    with pytest.raises(A.Denied):
        A._check_env_extra({"ANDROID_HOME": ""})
    with pytest.raises(A.Denied):
        A._check_env_extra({"ANDROID_HOME": "x" * 4097})


def test_build_拒绝危险_extra_args_不进子进程(project):
    _fake_gradlew(project)
    out = A.run_action("build", {"project": str(project), "task": "assembleDebug",
                                 "extra_args": ["--init-script", "evil.gradle"]})
    assert out["ok"] is False and out.get("denied")
