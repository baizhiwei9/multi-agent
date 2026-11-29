"""上传前脱敏：仓库里不允许出现硬编码 Key / webhook，本地 Key 文件必须被忽略。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN = ROOT / "scripts" / "scan_secrets.py"


def _run(args, cwd=ROOT):
    return subprocess.run([sys.executable, str(SCAN), *args], cwd=str(cwd),
                          capture_output=True, text=True, timeout=120)


def test_tracked_files_are_clean():
    proc = _run(["--root", str(ROOT)])
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_llm_local_key_file_is_gitignored():
    proc = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "config/llm.local.json"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, "config/llm.local.json 必须在 .gitignore 里"
    assert "config/llm.local.json" in proc.stdout


def test_scanner_catches_planted_key(tmp_path):
    # 运行时拼出来，避免测试文件自己带上"看起来像 Key"的字面量
    planted = "sk-" + "a1b2c3d4e5f6" * 3
    (tmp_path / "leak.py").write_text(f'TOKEN = "{planted}"\n', encoding="utf-8")
    proc = _run(["--root", str(tmp_path), "--all"])
    assert proc.returncode == 1
    assert "疑似密钥" in proc.stderr
    assert planted not in proc.stdout          # 输出只能有掩码


def test_scanner_ignores_placeholders(tmp_path):
    (tmp_path / "ok.py").write_text(
        'TOKEN = "sk-<your-key>"\nURL = "${ENV:LLM_TOKEN}"\n', encoding="utf-8")
    proc = _run(["--root", str(tmp_path), "--all"])
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_scanner_catches_webhook(tmp_path):
    hook = "open.feishu.cn/open-apis/bot/v2/hook/" + "6d34534a-1111-2222-3333-444455556666"
    (tmp_path / "hook.py").write_text(f'URL = "https://{hook}"\n', encoding="utf-8")
    proc = _run(["--root", str(tmp_path), "--all"])
    assert proc.returncode == 1
    assert "飞书 webhook" in proc.stdout


def test_scan_all_skips_gitignored_local_key(tmp_path):
    """--all 打包/发版前用，不能把 gitignore 掉的本地 Key 文件当成泄漏。"""
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True)
    (tmp_path / ".gitignore").write_text("secret.json\n", encoding="utf-8")
    planted = "sk-" + "a1b2c3d4e5f6" * 3
    (tmp_path / "secret.json").write_text('{"token": "%s"}' % planted, encoding="utf-8")
    proc = _run(["--root", str(tmp_path), "--all"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
