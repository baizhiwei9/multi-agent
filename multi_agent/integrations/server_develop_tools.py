"""Server Develop 前置检查：按需求与仓库判断需要哪些外部工具，并检查是否可用。

检查结果用于页面在开发前提示用户：缺什么、为什么需要、怎么装；已知可安全自动
安装的 Python 包（pytest / PyInstaller）提供 ``install_command``，页面可以一键安装。
系统级工具（JDK、Android SDK、Gradle…）不给自动命令，只给可复制的安装提示，
避免面板在未获明确许可时改动宿主机环境。
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "out",
             ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build"}

EXE_RE = re.compile(
    r"(?i)(?<![a-z])exe(?![a-z])|windows|win32|可执行|桌面应用|桌面程序|安装包|"
    r"pyinstaller")
ANDROID_RE = re.compile(
    r"(?i)android|安卓|(?<![a-z])apk(?![a-z])|(?<![a-z])aab(?![a-z])")
DOCKER_RE = re.compile(r"(?i)docker|容器镜像|镜像构建")

#: 缺了就跑不了整条流程的工具；其余（打包/构建工具）可以在用户明确选择后跳过。
ESSENTIAL_TOOLS = {"git", "python", "pytest", "dsh"}

TOOL_META: Dict[str, Dict[str, Any]] = {
    "git": {
        "title": "Git",
        "install_hint": "安装 Git（如 `apt-get install -y git` 或系统安装包）",
    },
    "python": {
        "title": "Python 3",
        "install_hint": "安装 Python 3.9+",
    },
    "pytest": {
        "title": "pytest",
        "install_hint": "`python -m pip install --user pytest`",
        "pip_package": "pytest",
    },
    "dsh": {
        "title": "DeepSeek Harness CLI",
        "install_hint": "安装 DeepSeek Harness CLI（项目提供 `dsh` 命令）",
    },
    "pyinstaller": {
        "title": "PyInstaller",
        "install_hint": "`python -m pip install --user pyinstaller`",
        "pip_package": "pyinstaller",
    },
    "node": {"title": "Node.js", "install_hint": "安装 Node.js 18+"},
    "npm": {"title": "npm", "install_hint": "随 Node.js 安装，或启用 corepack"},
    "pnpm": {"title": "pnpm", "install_hint": "`npm i -g pnpm` 或 `corepack enable`"},
    "yarn": {"title": "Yarn", "install_hint": "`npm i -g yarn` 或 `corepack enable`"},
    "electron_builder": {
        "title": "electron-builder",
        "install_hint": "在目标仓库执行 `npm install --save-dev electron-builder`",
    },
    "java": {"title": "JDK / java", "install_hint": "安装 JDK（如 `apt-get install -y default-jdk`）"},
    "gradle": {
        "title": "Gradle",
        "install_hint": "优先使用仓库自带 `./gradlew`；否则安装 Gradle",
    },
    "android_sdk": {
        "title": "Android SDK",
        "install_hint": "安装 Android SDK 并设置 ANDROID_HOME / ANDROID_SDK_ROOT（含 sdkmanager）",
    },
    "dotnet": {"title": ".NET SDK", "install_hint": "安装 .NET SDK"},
    "go": {"title": "Go", "install_hint": "安装 Go"},
    "cargo": {"title": "Rust / Cargo", "install_hint": "安装 Rust 工具链（rustup）"},
    "gcc": {"title": "C/C++ 编译器", "install_hint": "安装 gcc/g++（build-essential）"},
    "cmake": {"title": "CMake", "install_hint": "安装 cmake"},
    "make": {"title": "Make", "install_hint": "安装 make"},
    "docker": {"title": "Docker", "install_hint": "安装 Docker 并启动 daemon"},
}


def _version(argv: Sequence[str], timeout: float = 4.0) -> str:
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return "版本查询超时"
    except OSError:
        return ""
    out = (proc.stdout or "") + (proc.stderr or "")
    for line in out.splitlines():
        text = line.strip()
        if text:
            return text[:200]
    return ""


def _check_binary(binary: str, version_args: Sequence[str] = ("--version",)
                  ) -> Dict[str, Any]:
    path = shutil.which(binary)
    if not path:
        return {"found": False, "version": "", "path": ""}
    return {"found": True, "path": path,
            "version": _version([path, *version_args])}


def _check_module(module: str) -> Dict[str, Any]:
    code = (
        "import importlib, sys\n"
        f"m = importlib.import_module({module!r})\n"
        "print(getattr(m, '__version__', getattr(m, 'VERSION', '')) or '')\n"
    )
    try:
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, timeout=8)
    except (subprocess.TimeoutExpired, OSError):
        return {"found": False, "version": "", "path": ""}
    if proc.returncode != 0:
        return {"found": False, "version": "", "path": ""}
    return {"found": True, "version": (proc.stdout or "").strip()[:200],
            "path": f"{sys.executable} -m {module}"}


def _check_tool(tool_id: str, repo: Path) -> Dict[str, Any]:
    if tool_id == "python":
        return {"found": True, "version": platform.python_version(),
                "path": sys.executable}
    if tool_id == "pytest":
        return _check_module("pytest")
    if tool_id == "pyinstaller":
        mod = _check_module("PyInstaller")
        if mod.get("found"):
            return mod
        return _check_binary("pyinstaller")
    if tool_id == "dsh":
        path = shutil.which("dsh")
        return {"found": bool(path), "path": path or "", "version": ""}
    if tool_id == "git":
        return _check_binary("git", ("--version",))
    if tool_id == "node":
        return _check_binary("node", ("-v",))
    if tool_id == "npm":
        return _check_binary("npm", ("-v",))
    if tool_id == "pnpm":
        return _check_binary("pnpm", ("-v",))
    if tool_id == "yarn":
        return _check_binary("yarn", ("--version",))
    if tool_id == "java":
        return _check_binary("java", ("-version",))
    if tool_id == "gradle":
        wrapper = repo / "gradlew"
        if wrapper.is_file():
            return {"found": True, "path": str(wrapper), "version": "仓库自带 gradlew"}
        return _check_binary("gradle", ("--version",))
    if tool_id == "android_sdk":
        for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            value = os.environ.get(var)
            if value and Path(value).expanduser().is_dir():
                return {"found": True, "path": value, "version": f"{var} 已设置"}
        for binary in ("sdkmanager", "adb"):
            path = shutil.which(binary)
            if path:
                return {"found": True, "path": path, "version": f"通过 {binary} 找到"}
        return {"found": False, "path": "", "version": ""}
    if tool_id == "electron_builder":
        local = repo / "node_modules" / ".bin" / "electron-builder"
        if local.exists():
            return {"found": True, "path": str(local), "version": "仓库本地安装"}
        return _check_binary("electron-builder")
    if tool_id == "dotnet":
        return _check_binary("dotnet", ("--version",))
    if tool_id == "go":
        return _check_binary("go", ("version",))
    if tool_id == "cargo":
        return _check_binary("cargo", ("--version",))
    if tool_id == "gcc":
        return _check_binary("gcc", ("--version",))
    if tool_id == "cmake":
        return _check_binary("cmake", ("--version",))
    if tool_id == "make":
        return _check_binary("make", ("--version",))
    if tool_id == "docker":
        return _check_binary("docker", ("--version",))
    return {"found": False, "path": "", "version": ""}


def _repo_files(repo: Path, max_depth: int = 3) -> List[Path]:
    """列出仓库里浅层文件（只用于判断项目类型，不读大文件）。"""
    out: List[Path] = []
    if not repo.is_dir():
        return out
    for root, dirs, files in os.walk(repo):
        rel = Path(root).relative_to(repo)
        if len(rel.parts) > max_depth:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            out.append(repo / rel / name)
    return out


def _package_json_info(files: Sequence[Path], repo: Path) -> Dict[str, Any]:
    for file in files:
        if file.name != "package.json" or file.parent != repo:
            continue
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        deps = {}
        for key in ("dependencies", "devDependencies"):
            if isinstance(data.get(key), dict):
                deps.update(data[key])
        pm = str(data.get("packageManager") or "")
        return {"deps": deps, "packageManager": pm}
    return {}


def required_tools(requirement: str, repo: Path, *,
                   include_dsh: bool = True) -> Dict[str, Any]:
    """根据需求关键词和仓库类型推断需要的外部工具（不检查安装状态）。"""
    requirement = str(requirement or "")
    reasons: Dict[str, List[str]] = {}

    def need(tool_id: str, why: str) -> None:
        reasons.setdefault(tool_id, [])
        if why not in reasons[tool_id]:
            reasons[tool_id].append(why)

    # 当前流程自身必需
    need("git", "隔离工作副本与变更集评审")
    need("python", "运行测试门禁与生成发布包")
    need("pytest", "test-gate 发布前测试")
    if include_dsh:
        need("dsh", "启动 DSH harness 开发会话")

    files = _repo_files(repo)
    names = {f.name for f in files}
    top = repo
    python_files = [f for f in files if f.suffix == ".py"]
    android_project = bool(names & {"AndroidManifest.xml", "build.gradle",
                                    "build.gradle.kts", "settings.gradle",
                                    "settings.gradle.kts", "gradlew"})
    targets = ["source_zip"]
    pkg = _package_json_info(files, top)
    pkg_deps = pkg.get("deps") or {}

    # Android / APK
    if ANDROID_RE.search(requirement) or android_project:
        targets.append("android_apk")
        need("java", "Android/Gradle 构建需要 JVM")
        need("gradle", "Android 构建")
        need("android_sdk", "Android SDK（ANDROID_HOME / sdkmanager）")

    # Windows / exe / 桌面
    if EXE_RE.search(requirement):
        targets.append("windows_exe")
        if python_files or "pyproject.toml" in names or "setup.py" in names:
            need("pyinstaller", "把 Python 项目打包成 exe/可执行文件")
        if "package.json" in names:
            need("node", "Node/Electron 桌面打包")
            if "electron" in pkg_deps or "electron-builder" in pkg_deps:
                need("electron_builder", "Electron 桌面安装包")

    # Node 项目本身需要 Node 工具链
    if "package.json" in names:
        need("node", "仓库包含 package.json")
        pm = str(pkg.get("packageManager") or "")
        if "pnpm-lock.yaml" in names or pm.startswith("pnpm"):
            need("pnpm", "仓库使用 pnpm")
        elif "yarn.lock" in names or pm.startswith("yarn"):
            need("yarn", "仓库使用 Yarn")
        else:
            need("npm", "仓库使用 npm")

    if "go.mod" in names:
        need("go", "仓库包含 go.mod")
    if "Cargo.toml" in names:
        need("cargo", "仓库包含 Cargo.toml")
    if names & {"global.json", "Directory.Build.props"} or any(
            f.suffix in (".csproj", ".sln") for f in files):
        need("dotnet", "仓库包含 .NET 工程")
    if "CMakeLists.txt" in names:
        need("cmake", "仓库包含 CMakeLists.txt")
        need("make", "CMake 构建")
        need("gcc", "C/C++ 编译")
    elif "Makefile" in names:
        need("make", "仓库包含 Makefile")
        need("gcc", "C/C++ 编译")
    if DOCKER_RE.search(requirement):
        targets.append("docker_image")
        need("docker", "需求包含容器/镜像")

    return {"reasons": reasons, "targets": targets,
            "files": files, "package": pkg}


def _install_command(tool_id: str) -> List[str]:
    meta = TOOL_META.get(tool_id) or {}
    package = meta.get("pip_package")
    if package:
        return [sys.executable, "-m", "pip", "install", "--user", str(package)]
    return []


def analyze(repo_root: str, requirement: str = "", *,
            include_dsh: bool = True) -> Dict[str, Any]:
    repo = Path(repo_root).expanduser().resolve()
    if not repo.is_dir():
        return {"ok": False, "error": f"仓库不存在：{repo_root}", "tools": []}
    inferred = required_tools(requirement, repo, include_dsh=include_dsh)
    reasons: Dict[str, List[str]] = inferred["reasons"]
    tools: List[Dict[str, Any]] = []
    for tool_id, why in reasons.items():
        meta = TOOL_META.get(tool_id)
        if meta is None:
            continue
        check = _check_tool(tool_id, repo)
        install_command = _install_command(tool_id)
        tools.append({
            "id": tool_id,
            "title": meta.get("title") or tool_id,
            "required": True,
            "essential": tool_id in ESSENTIAL_TOOLS,
            "why": "；".join(why),
            "found": bool(check.get("found")),
            "version": str(check.get("version") or ""),
            "path": str(check.get("path") or ""),
            "install_hint": str(meta.get("install_hint") or ""),
            "auto_install": bool(install_command),
            "install_command": install_command,
        })
    missing = [t["id"] for t in tools if not t["found"]]
    essential_missing = [t["id"] for t in tools
                         if not t["found"] and t.get("essential")]
    return {
        "ok": not missing,
        "repo_root": str(repo),
        "requirement": str(requirement or ""),
        "targets": inferred["targets"],
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "python": platform.python_version(),
        },
        "tools": tools,
        "missing": missing,
        "essential_missing": essential_missing,
        "auto_installable": [t["id"] for t in tools
                             if not t["found"] and t["auto_install"]],
        "summary": {
            "required": len(tools),
            "found": len(tools) - len(missing),
            "missing": len(missing),
        },
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def install_tools(tool_ids: Sequence[str], analysis: Dict[str, Any],
                  *, timeout_s: float = 300.0) -> Dict[str, Any]:
    """只执行 analysis 里已有、且声明了 install_command 的受控安装命令。"""
    wanted = [str(x) for x in tool_ids if str(x).strip()]
    by_id = {str(t.get("id")): t for t in (analysis.get("tools") or [])}
    results: List[Dict[str, Any]] = []
    for tool_id in wanted:
        tool = by_id.get(tool_id)
        if tool is None:
            results.append({"id": tool_id, "ok": False,
                            "error": "这个工具不在当前前置检查清单里"})
            continue
        if tool.get("found"):
            results.append({"id": tool_id, "ok": True, "skipped": "已经安装"})
            continue
        command = list(tool.get("install_command") or [])
        if not command:
            results.append({"id": tool_id, "ok": False,
                            "error": "没有自动安装命令，需要手动安装",
                            "hint": tool.get("install_hint") or ""})
            continue
        started = time.time()
        try:
            proc = subprocess.run(command, capture_output=True, text=True,
                                  timeout=timeout_s)
            output = ((proc.stdout or "") + (proc.stderr or ""))[-2000:]
            results.append({"id": tool_id, "ok": proc.returncode == 0,
                            "returncode": proc.returncode,
                            "command": command,
                            "output": output,
                            "elapsed_s": round(time.time() - started, 2)})
        except subprocess.TimeoutExpired:
            results.append({"id": tool_id, "ok": False, "error": "安装超时",
                            "command": command, "elapsed_s": timeout_s})
        except OSError as exc:
            results.append({"id": tool_id, "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                            "command": command})
    return {"ok": all(r.get("ok") for r in results),
            "results": results}


__all__ = ["analyze", "install_tools", "required_tools", "TOOL_META",
           "ESSENTIAL_TOOLS"]
