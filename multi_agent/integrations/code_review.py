"""代码评审（capability=`reviewer`，action=`review`）—— 只审"这次改了什么"。

和 `auditor/code` 的分工
------------------------
    auditor/code   全仓快照，判"领域对不对"（协议↔实现、迁移、经济、验收）
    reviewer/review  变更集，判"这次改动本身"（语法、密钥、裸 except、调试输出、
                     规则命中），并且**每个结论都带行号**

为什么单独一层
--------------
评审里不能出错的环节（选文件、过滤、分组、定位、去噪）全部是确定性代码，
模型只在 `llm_review` 回调里做语义判断。默认不回调 -> 0 token、可复算、可卡闸门。

用法
----
    from multi_agent.integrations.code_review import review, register
    out = review({"repo_root": "/path/repo", "mode": "range", "base": "HEAD~1"})

    python -m multi_agent.integrations.code_review --repo . --from HEAD~1 --preview
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

MAX_FILES_PER_GROUP = 10
SMALL_GROUP_MERGE_LINES = 200
GREATER_THAN_BUDGET_RATIO = 0.8
MAX_FILE_CHANGED_LINES = 3000      # 单文件超过就不派（生成物/批量改动）
LARGE_CHANGE_TOTAL = 800           # 整次改动小于这个行数时不做占比判断
DEFAULT_CONF = {"include": [], "exclude": [], "rules": []}

SECRET_PATH_RE = re.compile(
    r"(^|/)(\.env(\..*)?|id_rsa|id_ed25519|.*\.pem|.*\.key|secrets?\.(json|ya?ml)|credentials)$",
    re.I)
DEFAULT_EXCLUDE = [
    (re.compile(r"(^|/)(tests?|__tests__|spec)/"), "test_files"),
    (re.compile(r"(^|/)(node_modules|vendor|third_party|Plugins|sdk|sdk_src)/"), "vendored_deps"),
    (re.compile(r"(^|/)(dist|build|out|target|__pycache__|\.venv|\.git)/"), "build_output"),
    (re.compile(r"(^|/)generated/"), "generated_code"),
    (re.compile(r"\.min\.(js|css)$"), "minified"),
    (re.compile(r"\.(lock|snap)$"), "lockfile"),
    (re.compile(r"(_pb2\.py|\.pb\.go)$"), "generated_proto"),
    (re.compile(r"(^|/)assets?/"), "game_assets"),
    (re.compile(r"\.(uasset|umap|prefab|meta|fbx|png|jpg|jpeg|wav|mp3|ogg)$", re.I), "binary_asset"),
]
SUPPORTED_EXT = {".py", ".go", ".ts", ".tsx", ".js", ".jsx", ".java", ".kt", ".rs",
                 ".c", ".h", ".cpp", ".cc", ".cs", ".rb", ".php", ".swift", ".sql",
                 ".json", ".yaml", ".yml", ".toml", ".md", ".proto", ".sh", ".lua"}

# ── 内置确定性检查：只在这个文件里加规则，不要去改引擎调用方
BUILTIN_CHECKS: List[Dict[str, Any]] = [
    {"id": "syntax_error", "severity": "error", "desc": "改动后的文件无法解析"},
    {"id": "secret_hardcoded", "severity": "error",
     "pattern": r"(?i)(api[_-]?key|secret|passwd|password|access[_-]?token|private[_-]?key"
                r"|sk_live_)[\"']?\s*[:=]\s*[\"'][^\"'\s]{8,}",
     "desc": "硬编码密钥/口令"},
    {"id": "broad_except", "severity": "error",
     "pattern": r"except\s*(Exception)?\s*:\s*$",
     "desc": "裸 except / 吞掉所有异常"},
    {"id": "debug_print", "severity": "warn", "pattern": r"^\s*print\s*\(",
     "desc": "调试输出残留（应改用日志）"},
    {"id": "todo_left", "severity": "info", "pattern": r"(TODO|FIXME|XXX)\b",
     "desc": "改动里留下 TODO/FIXME"},
    {"id": "debug_route", "severity": "warn",
     "pattern": r"@(route|app\.(get|post|put|delete))\([^)]*[\"']/.*debug",
     "desc": "把 debug 接口暴露成路由"},
]

# ── 结构类红线（文件级谓词，不吃 token）
# 口径引自 pstack 的 thermo-nuclear-code-quality-review（cursor/plugins, MIT）：
#   文件跨 1000 行、在无关路径上堆新条件、只做转发的薄包装，都按结构问题报，不当风格小疵。
LARGE_FILE_LINES = 1000            # 文件总量阈值（只在“本次改动把它推过线”时报）
CODE_SUFFIXES = {".py", ".go", ".ts", ".tsx", ".js", ".jsx", ".java", ".kt", ".rs",
                 ".c", ".h", ".cpp", ".cc", ".cs", ".rb", ".php", ".swift"}
BRANCH_PILEUP = 3                  # 单个 hunk 新增分支数达到这个量且没有新增函数 -> 报
BRANCH_LINE_RE = re.compile(r"\s*(?:if|elif|else)\b")
DEF_LINE_RE = re.compile(r"\s*(?:async\s+def|def|class)\s+\w+")
WRAPPER_RE = re.compile(r"return\s+(?:self\.)?[\w.]+\s*\(.*\)\s*#?.*")

# ── 注释与抑制器审计
# 口径引自 pstack 的 comment-sicko（cursor/plugins, MIT）：抑制器和长辩解注释要按白名单审，
# 白名单只有：法务/许可、带错误码的抑制器、外部依赖强制、公共 API 契约、issue/RFC 链接。
SUPPRESSION_RE = re.compile(
    r"(#\s*(?:noqa|nosec|type:\s*ignore)\b|@ts-(?:ignore|expect-error)\b|eslint-disable\b)",
    re.I)
SUPPRESSION_CODED_RE = re.compile(
    r"(?:noqa|nosec)\s*:\s*[A-Z]+\d+|type:\s*ignore\[|@ts-(?:ignore|expect-error)\s*\["
    r"|eslint-disable[^\n]*--\s*\S", re.I)
COMMENT_LINE_RE = re.compile(r"^\s*(#|//|/\*|\*)")
COMMENT_START_RE = re.compile(r"(#|//|/\*)")
QUOTE_CHARS = "\"'`"
AUDITED_SUFFIXES = CODE_SUFFIXES | {".sh", ".sql"}
JUSTIFY_RE = re.compile(
    r"(important|do not remove|too risky|fine for now|works? for now"
    r"|不要删|别删|暂时这样|先这样|风险太大|以后再说|临时方案)", re.I)
WHITELIST_COMMENT_RE = re.compile(
    r"(copyright|license|spdx|prettier-ignore|https?://|\b(?:issue|rfc|pr)\s*#?\d+)", re.I)
LONG_COMMENT = 80                  # 超过这个长度的“讲道理”注释才算辩解


# ═══════════════════════════════════════════ diff
@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: List[str] = field(default_factory=list)


@dataclass
class FileDiff:
    path: str
    status: str = "M"
    additions: int = 0
    deletions: int = 0
    binary: bool = False
    hunks: List[Hunk] = field(default_factory=list)

    @property
    def changed_lines(self) -> int:
        return self.additions + self.deletions

    def added(self) -> List[Tuple[int, str]]:
        """[(新侧行号, 内容)]，只取新增行（评审结论要挂在这里）。"""
        out: List[Tuple[int, str]] = []
        for h in self.hunks:
            ln = h.new_start
            for line in h.lines:
                tag, body = line[:1], line[1:]
                if tag == "-":
                    continue
                if tag == "+":
                    out.append((ln, body))
                ln += 1
        return out

    def new_side(self) -> List[Tuple[int, str]]:
        out: List[Tuple[int, str]] = []
        for h in self.hunks:
            ln = h.new_start
            for line in h.lines:
                tag, body = line[:1], line[1:]
                if tag == "-":
                    continue
                out.append((ln, body))
                ln += 1
        return out


def _git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                           text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_diff(text: str) -> List[FileDiff]:
    files: List[FileDiff] = []
    cur: Optional[FileDiff] = None
    hunk: Optional[Hunk] = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            cur = FileDiff(path="")
            files.append(cur)
            hunk = None
            continue
        if cur is None:
            continue
        if line.startswith("new file mode"):
            cur.status = "A"
        elif line.startswith("deleted file mode"):
            cur.status = "D"
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            cur.binary = True
        elif line.startswith("+++ b/"):
            cur.path = line[6:]
        elif line.startswith("--- a/") and not cur.path:
            cur.path = line[6:]
        elif line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                hunk = Hunk(int(m.group(1)), int(m.group(2) or 1),
                            int(m.group(3)), int(m.group(4) or 1))
                cur.hunks.append(hunk)
        elif hunk is not None and line[:1] in "+- ":
            hunk.lines.append(line)
            if line.startswith("+"):
                cur.additions += 1
            elif line.startswith("-"):
                cur.deletions += 1
    return [f for f in files if f.path]


def _repo_root(params: Dict[str, Any]) -> Optional[Path]:
    """repo_root 必须是显式给出的目录；空串不能变成当前工作目录。"""
    raw = (params or {}).get("repo_root") or (params or {}).get("repo")
    if not isinstance(raw, str) or not raw.strip():
        return None
    root = Path(raw)
    return root if root.is_dir() else None


def _window_fingerprint(files: Sequence[FileDiff], root: Path) -> str:
    """评审窗口的指纹：diff + 变更文件全文。

    plan 时算一次，review_group 执行时再算一次并比对，防止 workspace/分布式
    worker 在 plan 与 review 之间看到不同的代码或行号。
    """
    h = hashlib.sha256()
    for fd in sorted(files, key=lambda f: f.path):
        h.update(fd.path.encode("utf-8", "replace")); h.update(b"\0")
        h.update(fd.status.encode("utf-8", "replace")); h.update(b"\0")
        h.update(str(fd.changed_lines).encode("ascii")); h.update(b"\0")
        for hunk in fd.hunks:
            h.update(f"{hunk.old_start},{hunk.old_len},{hunk.new_start},"
                     f"{hunk.new_len}".encode("ascii"))
            h.update(b"\0")
            for line in hunk.lines:
                h.update(line.encode("utf-8", "replace")); h.update(b"\0")
        try:
            h.update((root / fd.path).read_bytes())
        except OSError:
            pass
        h.update(b"\0")
    return h.hexdigest()


_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@{}~^:+-]*$")
_HARD_WINDOW_ERRORS = ("not_a_git_repo", "missing_base", "bad_ref")
_WINDOW_ERROR_MESSAGES = {
    "not_a_git_repo": "目录不是 git 仓库",
    "missing_base": "mode=range 缺少 base",
    "bad_ref": "git 引用非法或不存在",
}


def _is_git_repo(root: Path) -> bool:
    return _git(root, "rev-parse", "--is-inside-work-tree").strip() == "true"


def _valid_commit(root: Path, ref: str) -> bool:
    """引用必须是已有提交，且不能以 - 开头被 git 当成选项。"""
    ref = str(ref or "").strip()
    if not ref or ref.startswith("-") or not _REF_RE.match(ref):
        return False
    return bool(_git(root, "rev-parse", "--verify", "--quiet",
                     f"{ref}^{{commit}}").strip())


def collect_changes(root: Path, mode: str = "workspace", base: str = "",
                    head: str = "HEAD") -> Tuple[List[FileDiff], str]:
    """三种模式，和 `git diff` 的语义一致；无 git / 非仓库时返回空并给原因。"""
    if not _is_git_repo(root):
        return [], "not_a_git_repo"
    if mode == "range":
        if not base:
            return [], "missing_base"
        head = head or "HEAD"
        if not _valid_commit(root, base) or not _valid_commit(root, head):
            return [], "bad_ref"
        if head == base:
            # `--from HEAD` 且不另给终点：等价 `git diff HEAD`（相对该点的工作区改动）
            return parse_diff(_git(root, "diff", "-U3", base)), ""
        mb = _git(root, "merge-base", base, head).strip()
        if not mb:
            return [], "bad_ref"
        return parse_diff(_git(root, "diff", "-U3", mb, head)), ""
    if mode == "commit":
        ref = base or head or "HEAD"
        if not _valid_commit(root, ref):
            return [], "bad_ref"
        return parse_diff(_git(root, "show", "--format=", "-U3", ref)), ""
    if base:
        # workspace + base：相对固定基线比较工作区（含已提交检查点与未提交改动），
        # 避免返工 checkpoint 提交后评审/发布只看最后一轮增量。
        if not _valid_commit(root, base):
            return [], "bad_ref"
        files = parse_diff(_git(root, "diff", "-U3", base))
    else:
        files = parse_diff(_git(root, "diff", "-U3", "HEAD"))
    untracked: List[str] = []
    for line in _git(root, "status", "--porcelain").splitlines():
        if not line.startswith("?? "):
            continue
        rel = line[3:]
        p = root / rel
        if p.is_dir():
            untracked.extend(str(x.relative_to(root)) for x in p.rglob("*")
                             if x.is_file() and ".git" not in x.parts)
        elif p.is_file():
            untracked.append(rel)
    for rel in untracked:
        p = root / rel
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lines = text.splitlines()
        fd = FileDiff(path=rel, status="A", additions=len(lines))
        fd.hunks = [Hunk(0, 0, 1, len(lines), ["+" + l for l in lines])]
        files.append(fd)
    return files, ""


_SINCE_ALIAS = {"today": "midnight", "今天": "midnight",
               "yesterday": "midnight yesterday", "昨天": "midnight yesterday"}


def resolve_since(spec: str) -> str:
    """把 today / 今天 / yesterday / 7d / YYYY-MM-DD 翻成 git `--since` 表达式。"""
    s = (spec or "today").strip().lower()
    if s in _SINCE_ALIAS:
        return _SINCE_ALIAS[s]
    if s.endswith("d") and s[:-1].isdigit():
        return f"{int(s[:-1])} days ago"
    return s


def commits_since(root: Path, spec: str, head: str = "HEAD") -> List[Dict[str, Any]]:
    """按时间窗列提交（新→旧）；没有任何提交就返回空表。"""
    out = _git(root, "log", head, f"--since={resolve_since(spec)}",
               "--format=%H%x09%h%x09%ad%x09%s", "--date=short")
    rows: List[Dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            rows.append({"sha": parts[0], "short": parts[1],
                         "date": parts[2], "subject": parts[3]})
    return rows


def collect_since(root: Path, spec: str, head: str = "HEAD",
                  include_workspace: bool = False
                  ) -> Tuple[List[FileDiff], str, List[Dict[str, Any]]]:
    """一段时间内的提交 → 一个合并变更集（最早提交的父 → head）。

    评审要的是"这批提交整体引入了什么"，所以把 N 个提交合成一个 diff，
    而不是逐提交各出一个结论（逐提交会把同一行的反复修改报三遍）。
    """
    if not _is_git_repo(root):
        return [], "not_a_git_repo", []
    head = head or "HEAD"
    if not _valid_commit(root, head):
        return [], "bad_ref", []
    commits = commits_since(root, spec, head)
    if not commits:
        return [], "no_commits_since", []
    oldest = commits[-1]["sha"]
    base = _git(root, "rev-parse", f"{oldest}^").strip()
    if not base:                                   # 仓库首个提交：用空树当基线
        base = _git(root, "hash-object", "-t", "tree", "/dev/null").strip()
    files = parse_diff(_git(root, "diff", "-U3", base, head))
    if include_workspace:
        ws, _ = collect_changes(root, "workspace")
        seen = {f.path for f in files}
        files = files + [f for f in ws if f.path not in seen]
    return files, "", commits


# ═══════════════════════════════════════════ 规则（四层）
def _glob_to_regex(pat: str) -> "re.Pattern[str]":
    out, i = [], 0
    while i < len(pat):
        c = pat[i]
        if c == "*" and i + 1 < len(pat) and pat[i + 1] == "*":
            out.append(".*")
            i += 2
            if i < len(pat) and pat[i] == "/":
                out.append("/?")
                i += 1
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def load_rule_layers(repo_root: Optional[Path], explicit: Optional[Dict[str, Any]] = None
                     ) -> List[Dict[str, Any]]:
    """高→低：本次显式 > 仓库 .gameqa/rule.json > 团队 ~/.gameqa/rule.json > 内置。

    内置那层读 `integrations/rules/default_rules.json`（语言 + 游戏域约定）。
    """
    layers: List[Dict[str, Any]] = []
    if explicit:
        layers.append({**explicit, "name": "explicit"})
    if repo_root:
        layers.append({**_read_json(Path(repo_root) / ".gameqa" / "rule.json"),
                       "name": "project"})
    home = Path(os.environ.get("GAMEQA_HOME", str(Path.home() / ".gameqa")))
    layers.append({**_read_json(home / "rule.json"), "name": "team"})
    layers.append({**_read_json(Path(__file__).parent / "rules" / "default_rules.json"),
                   "name": "builtin"})
    return layers


def resolve_rule(path: str, layers: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """第一个命中的 pattern 赢；`merge_builtin=True` 时叠加内置规则文本。"""
    builtin = ""
    for layer in layers:                                # 只收集真正的 builtin 层
        if layer.get("name") != "builtin":
            continue
        for entry in layer.get("rules", []):
            if _glob_to_regex(entry.get("path", "")).search(path):
                builtin = entry.get("rule", "")
                break
        break
    for layer in layers:
        for entry in layer.get("rules", []):
            if _glob_to_regex(entry.get("path", "")).search(path):
                text = entry.get("rule", "")
                if entry.get("merge_builtin") and builtin:
                    text = text + "\n---- builtin ----\n" + builtin
                return {"layer": layer.get("name"), "rule": text,
                        "pattern": entry.get("path")}
    return {"layer": "builtin", "rule": builtin, "pattern": None}


# ═══════════════════════════════════════════ 过滤
def six_gate_filter(files: Sequence[FileDiff], conf: Dict[str, Any]
                    ) -> Tuple[List[FileDiff], List[Dict[str, Any]]]:
    include = [_glob_to_regex(g) for g in conf.get("include", [])]
    exclude = [_glob_to_regex(g) for g in conf.get("exclude", [])]
    total = sum(max(f.changed_lines, 1) for f in files)
    kept: List[FileDiff] = []
    dropped: List[Dict[str, Any]] = []

    def drop(fd: FileDiff, reason: str, detail: str = "") -> None:
        dropped.append({"path": fd.path, "reason": reason, "detail": detail})

    for fd in files:
        if fd.binary:
            drop(fd, "binary"); continue
        if SECRET_PATH_RE.search(fd.path):
            drop(fd, "secret_path", "内容不许进模型，include 也不放行"); continue
        if any(r.search(fd.path) for r in exclude):
            drop(fd, "user_exclude"); continue
        bypass = any(r.search(fd.path) for r in include)
        if not bypass and Path(fd.path).suffix.lower() not in SUPPORTED_EXT:
            drop(fd, "unsupported_ext", Path(fd.path).suffix or "(无扩展名)"); continue
        if not bypass:
            hit = next((why for r, why in DEFAULT_EXCLUDE if r.search(fd.path)), None)
            if hit:
                drop(fd, "default_path", hit); continue
        if fd.status == "D":
            drop(fd, "deleted"); continue
        # 绝对预算优先：小仓里唯一改动文件不应因为"占全部改动 81%"就被丢掉
        if fd.changed_lines > MAX_FILE_CHANGED_LINES:
            drop(fd, "too_large", f"{fd.changed_lines} 行 > 单文件上限 {MAX_FILE_CHANGED_LINES}")
            continue
        if total > LARGE_CHANGE_TOTAL and fd.changed_lines / total > GREATER_THAN_BUDGET_RATIO:
            drop(fd, "too_large",
                 f"{fd.changed_lines}/{total} 行 = {fd.changed_lines / total:.0%}；"
                 f"整次改动过大，单文件独吞预算")
            continue
        kept.append(fd)
    return kept, dropped


# ═══════════════════════════════════════════ 分组
SEMANTIC_BUCKET = [
    (re.compile(r"^(proto|docs|api)/"), "protocol"),
    (re.compile(r"^(config|data|resources)/"), "config"),
    (re.compile(r"^migrations?/"), "migration"),
    (re.compile(r"^(ops|deploy|ci)/"), "ops"),
    (re.compile(r"^(server|src|app|pkg|internal)/"), "handler"),
]


def group_files(files: Sequence[FileDiff], grouper: Optional[Callable] = None
                ) -> List[Dict[str, Any]]:
    """单文件自成组；2–3 文件且合计 <200 行合并；4+ 文件才问模型，不合法就回退。"""
    def local() -> List[Dict[str, Any]]:
        if not files:
            return []
        if len(files) == 1:
            return [{"id": "g1", "files": [files[0].path], "origin": "local",
                     "reason": "单文件，直接成组"}]
        total = sum(f.changed_lines for f in files)
        if len(files) <= 3 and total < SMALL_GROUP_MERGE_LINES:
            return [{"id": "g1", "files": [f.path for f in files], "origin": "local",
                     "reason": f"{len(files)} 文件 / {total} 行 < {SMALL_GROUP_MERGE_LINES}，按规则合并"}]
        buckets: Dict[str, List[str]] = {}
        for f in files:
            key = next((k for r, k in SEMANTIC_BUCKET if r.search(f.path)), None)
            if key is None:                      # 未命中的按顶层目录归桶，不再一股脑进 misc
                parts = f.path.split("/")
                key = parts[0] if len(parts) > 1 else "root"
            buckets.setdefault(key, []).append(f.path)
        groups: List[Dict[str, Any]] = []
        for k, v in buckets.items():
            for i in range(0, len(v), MAX_FILES_PER_GROUP):     # 单组 ≤10，超了切片
                chunk = v[i:i + MAX_FILES_PER_GROUP]
                groups.append({"id": f"g{len(groups) + 1}", "files": chunk,
                               "origin": "local",
                               "reason": f"桶 {k} 第 {i // MAX_FILES_PER_GROUP + 1} 片"
                                         f"（{len(v)} 文件，单组上限 {MAX_FILES_PER_GROUP}）"})
        return groups

    fallback = local()
    if not grouper or len(files) < 4:
        return fallback
    try:
        cand = grouper(files)
    except Exception as exc:                     # 模型侧异常不升级为失败
        return [{**g, "reason": g["reason"] + f"（模型分组异常：{exc}）"} for g in fallback]
    want = {f.path for f in files}
    seen: List[str] = []
    ok = bool(cand)
    cand_ids: List[str] = []
    for g in cand or []:
        if not isinstance(g, dict):
            ok = False
            break
        gf = g.get("files")
        if not isinstance(gf, list):
            ok = False
            break
        if len(gf) > MAX_FILES_PER_GROUP:
            ok = False
        seen.extend(gf)
        raw_id = g.get("id")
        if raw_id in (None, ""):
            continue
        if (isinstance(raw_id, bool)
                or not isinstance(raw_id, (str, int))
                or not str(raw_id).strip()):
            ok = False
            continue
        cand_ids.append(str(raw_id).strip())
    if len(cand_ids) != len(set(cand_ids)):
        ok = False
    if not ok or len(seen) != len(set(seen)) or set(seen) != want:
        return [{**g, "reason": g["reason"] + "（模型分组不合法，已回退本地规则）"}
                for g in fallback]
    used = set(cand_ids)
    out: List[Dict[str, Any]] = []
    next_num = 1
    for g in cand or []:
        raw_id = g.get("id")
        gid = ("" if raw_id in (None, "") else str(raw_id).strip())
        if not gid:
            while f"g{next_num}" in used:
                next_num += 1
            gid = f"g{next_num}"
            next_num += 1
        used.add(gid)
        out.append({**g, "id": gid, "origin": g.get("origin") or "model"})
    return out


# ═══════════════════════════════════════════ 检查
def _lineno_of(text: str, needle: str, base_line: int) -> int:
    if needle in text:
        return base_line + text[:text.index(needle)].count("\n")
    return base_line


def collect_checks(path: str, layers: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把各层 `rules[].checks` 里 path 匹配的那些收集起来（正则规则，不需要模型）。"""
    out: List[Dict[str, Any]] = []
    for layer in layers:
        for entry in layer.get("rules", []):
            if not entry.get("checks"):
                continue
            pat = entry.get("path") or "**/*"
            if _glob_to_regex(pat).search(path):
                for chk in entry["checks"]:
                    if isinstance(chk, dict) and chk.get("pattern"):
                        out.append({**chk, "layer": layer.get("name")})
    return out


# CLI / 脚本入口：print 是正常输出，不是"调试残留"（否则一个命令行仓能刷出上百条 warn）
CLI_PRINT_PATHS = (
    re.compile(r"(^|/)(cli|__main__|main)\.py$"),
    re.compile(r"^(scripts|examples|tools|bin|cmd)/"),
)


def _is_cli_path(path: str) -> bool:
    return any(r.search(path) for r in CLI_PRINT_PATHS)


def _read_text(root: Path, path: str) -> str:
    f = root / path
    return f.read_text(encoding="utf-8", errors="replace") if f.is_file() else ""


def _struct_findings(fd: FileDiff, root: Path, added: List[Tuple[int, str]]) -> List[Dict[str, Any]]:
    """结构类红线：只判能机械判定的三条，语义上的抽象好坏仍归 llm_review。"""
    out: List[Dict[str, Any]] = []
    if Path(fd.path).suffix.lower() not in CODE_SUFFIXES:
        return out
    full = _read_text(root, fd.path)
    total = len(full.splitlines())
    old_total = max(0, total - fd.additions + fd.deletions)
    if total > LARGE_FILE_LINES >= old_total:
        out.append({"code": "file_crosses_1000", "severity": "warn",
                    "message": f"本次改动把文件推到 {total} 行（阈值 {LARGE_FILE_LINES}），先拆再长",
                    "path": fd.path, "start_line": added[-1][0] if added else 0,
                    "existing_code": ""})
    for h in fd.hunks:
        new_lines = [line[1:] for line in h.lines if line[:1] == "+"]
        defs = sum(1 for line in new_lines if DEF_LINE_RE.match(line))
        # 只看同一缩进上的分支链：if/else/if 这种不相干的分支不算，if/elif/else 才算
        rows = [(len(line) - len(line.lstrip()), line)
                for line in new_lines if BRANCH_LINE_RE.match(line)]
        chain: List[str] = []
        if rows:
            base = min(indent for indent, _ in rows)
            chain = [line for indent, line in rows if indent == base]
        elifs = sum(1 for line in chain if re.match(r"\s*elif\b", line))
        if len(chain) >= BRANCH_PILEUP and elifs >= 1 and defs == 0:
            out.append({"code": "branch_pileup", "severity": "warn",
                        "message": f"同一层新增 {len(chain)} 路分支（含 {elifs} 个 elif）"
                                   "且没有新增函数，像是把特例塞进老路径；先抽成模型/状态机",
                        "path": fd.path, "start_line": h.new_start,
                        "existing_code": ""})
    for i, (ln, text) in enumerate(added):
        if not re.match(r"\s*(?:async\s+)?def\s+\w+\s*\(", text):
            continue
        body: List[str] = []
        for _, nxt in added[i + 1:]:
            stripped = nxt.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not nxt.startswith((" ", "\t")):
                break
            body.append(stripped)
            if len(body) >= 4:
                break
        if len(body) == 1 and WRAPPER_RE.fullmatch(body[0]):
            out.append({"code": "thin_wrapper", "severity": "info",
                        "message": "只做转发的薄包装（没有新增语义），调用方直接用原函数",
                        "path": fd.path, "start_line": ln, "existing_code": text.strip()})
    return out


def _comment_span(text: str) -> Optional[str]:
    """取出真正的注释部分：字符串、正则或反引号里的 #、// 不算注释。"""
    m = COMMENT_START_RE.search(text)
    if not m:
        return None
    if any(q in text[:m.start()] for q in QUOTE_CHARS):
        return None
    return text[m.start():]


def _comment_findings(added: List[Tuple[int, str]], suffix: str) -> List[Dict[str, Any]]:
    """抑制器与辩解注释：只报代码文件的新增行，白名单内的放过。"""
    out: List[Dict[str, Any]] = []
    if suffix not in AUDITED_SUFFIXES:
        return out
    for ln, text in added:
        span = _comment_span(text)
        if not span:
            continue
        stripped = span.strip()
        if not stripped:
            continue
        kept = bool(WHITELIST_COMMENT_RE.search(stripped))
        if SUPPRESSION_RE.search(stripped) and not kept \
                and not SUPPRESSION_CODED_RE.search(stripped):
            out.append({"code": "suppression_no_reason", "severity": "warn",
                        "message": "抑制器没写错误码也没写理由（白名单外的抑制器按缺陷处理）",
                        "path": "", "start_line": ln, "existing_code": stripped})
        if len(stripped) > LONG_COMMENT and JUSTIFY_RE.search(stripped):
            out.append({"code": "long_justification", "severity": "info",
                        "message": "长辩解注释：能写成结构约束就别写成散文",
                        "path": "", "start_line": ln, "existing_code": stripped})
    return out


def _check_file(fd: FileDiff, root: Path, rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """对"新增行"跑确定性检查。行号直接来自 diff，天然可锚定。"""
    findings: List[Dict[str, Any]] = []
    suffix = Path(fd.path).suffix.lower()
    added = fd.added()

    if suffix in (".py", ".json"):
        full = (root / fd.path).read_text(encoding="utf-8", errors="replace") \
            if (root / fd.path).is_file() else ""
        if suffix == ".py":
            try:
                compile(full, fd.path, "exec")
            except SyntaxError as e:
                findings.append({"code": "syntax_error", "severity": "error",
                                 "message": f"语法错误：{e.msg}", "path": fd.path,
                                 "start_line": int(e.lineno or 0),
                                 "existing_code": (e.text or "").strip()})
        else:
            try:
                json.loads(full)
            except ValueError as e:
                findings.append({"code": "syntax_error", "severity": "error",
                                 "message": f"JSON 解析失败：{e}", "path": fd.path,
                                 "start_line": 0, "existing_code": ""})

    checks = list(BUILTIN_CHECKS) + [r for r in rules if r.get("pattern")]
    for chk in checks:
        pat = chk.get("pattern")
        if not pat:
            continue
        scope = chk.get("path")
        if scope and not _glob_to_regex(scope).search(fd.path):
            continue
        try:
            rx = re.compile(pat)
        except re.error:
            continue
        for ln, text in added:
            if rx.search(text):
                findings.append({"code": chk["id"], "severity": chk.get("severity", "warn"),
                                 "message": chk.get("desc") or chk.get("message") or chk["id"],
                                 "path": fd.path, "start_line": ln,
                                 "existing_code": text.strip()})
    for f in findings:                      # CLI 入口的 print 降级，避免噪声淹没真问题
        if f["code"] == "debug_print" and _is_cli_path(f["path"]):
            f["severity"] = "info"
            f["message"] = "CLI/脚本入口的 print（按规则降为 info）"
    findings.extend(_struct_findings(fd, root, added))
    for f in _comment_findings(added, suffix):   # 注释审计只按行判，补回文件路径
        f["path"] = fd.path
        findings.append(f)
    return findings


def _norm(s: str) -> str:
    return " ".join((s or "").strip().split())


def anchor(finding: Dict[str, Any], fd: FileDiff, root: Path) -> Dict[str, Any]:
    """new 侧 → old 侧 → 全文 → 0。评审结论必须能被开发点开。"""
    if finding.get("start_line"):
        return {**finding, "anchor": "diff_new_side",
                "end_line": finding.get("end_line") or finding["start_line"]}
    snip = [x for x in (finding.get("existing_code") or "").splitlines() if x.strip()]
    if snip:
        want = [_norm(x) for x in snip]
        for side, anchor_name in ((fd.new_side(), "new_side_scan"),
                                  (fd.old_side() if hasattr(fd, "old_side") else [], "old_side_scan")):
            body = [(_norm(s)) for _, s in side]
            for i in range(len(body) - len(want) + 1):
                if body[i:i + len(want)] == want:
                    return {**finding, "start_line": side[i][0],
                            "end_line": side[i][0] + len(want) - 1, "anchor": anchor_name}
        f = root / finding["path"]
        if f.is_file():
            seq = [(i, l) for i, l in enumerate(
                f.read_text(encoding="utf-8", errors="replace").splitlines(), 1)]
            body = [_norm(s) for _, s in seq]
            for i in range(len(body) - len(want) + 1):
                if body[i:i + len(want)] == want:
                    return {**finding, "start_line": seq[i][0],
                            "end_line": seq[i][0] + len(want) - 1, "anchor": "file_scan"}
    return {**finding, "start_line": 0, "end_line": 0, "anchor": "unanchored"}


def drop_unfounded(findings: List[Dict[str, Any]], diffs: Dict[str, FileDiff]
                   ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """去噪：论断必须能在本次 diff 里找到依据，找不到就删（只删不增）。"""
    kept, dropped = [], []
    for f in findings:
        fd = diffs.get(f.get("path", ""))
        if fd is None:
            dropped.append({**f, "drop_reason": "not_in_change"}); continue
        flat = " ".join(_norm(l) for _, l in fd.added())
        ev = _norm(f.get("existing_code") or "")
        if ev and ev not in flat and f.get("anchor", "").startswith("diff") is False:
            dropped.append({**f, "drop_reason": "evidence_not_in_diff"}); continue
        kept.append(f)
    return kept, dropped


# ── 语义评审（llm_review）的证据门槛
# 协议引自 pstack 的 interrogate（cursor/plugins, MIT）：adversary 的每条发现必须带
# 可复现的命令与输出，主线程重跑后才算数；没有证据的结论一律丢。这里把“重跑”
# 做成显式开关（rerun_proof），默认只做字段门槛，未重跑的结论标 soft、不进 verdict。
PROOF_COMMAND_LIMIT = 500
PROOF_OUTPUT_LIMIT = 4000
PROOF_MATCH_CHARS = 120


def _proof_missing(finding: Dict[str, Any]) -> bool:
    proof = finding.get("proof")
    if not isinstance(proof, dict):
        return True
    return (not str(proof.get("command") or "").strip()
            or not str(proof.get("output") or "").strip())


def _rerun_proof(root: Path, proof: Dict[str, Any], timeout_s: int
                 ) -> Tuple[bool, str, str]:
    """在 repo 内重跑证明命令。不做 shell 展开，避免模型塞管道/重定向。"""
    import shlex
    cmd = str(proof.get("command") or "")[:PROOF_COMMAND_LIMIT]
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return False, "proof_command_unparsable", ""
    if not argv:
        return False, "proof_command_unparsable", ""
    try:
        r = subprocess.run(argv, cwd=str(root), capture_output=True, text=True,
                           timeout=max(1, int(timeout_s)))
    except subprocess.TimeoutExpired:
        return False, "proof_timeout", ""
    except (OSError, subprocess.SubprocessError):
        return False, "proof_run_failed", ""
    out = (r.stdout or "") + (r.stderr or "")
    want = _norm(proof.get("output"))[:PROOF_MATCH_CHARS]
    if want and want not in _norm(out):
        return False, "not_reproduced", out[:PROOF_OUTPUT_LIMIT]
    return True, "", out[:PROOF_OUTPUT_LIMIT]


def proof_gate(findings: List[Dict[str, Any]], root: Optional[Path] = None,
               rerun: bool = False, timeout_s: int = 60
               ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """按“发现必须被运行证明”过滤语义发现。

    返回 (kept, dropped, unverified)。kept 已按需标 proof.verified；
    unverified 是没重跑但字段齐全的，调用方应标 soft、不计入 verdict。
    """
    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    unverified: List[Dict[str, Any]] = []
    for f in findings:
        if f.get("origin") != "llm":
            kept.append(f)
            continue
        if _proof_missing(f):
            dropped.append({**f, "drop_reason": "no_proof"})
            continue
        if root is not None and rerun:
            ok, reason, out = _rerun_proof(root, f["proof"], timeout_s)
            if not ok:
                dropped.append({**f, "drop_reason": reason, "proof_output": out})
                continue
            kept.append({**f, "proof": {**f["proof"], "verified": True}})
        else:
            unverified.append(f)
    return kept, dropped, unverified


def _in_daemonic_process() -> bool:
    """daemon 进程不能再 fork 子进程（会抛 AssertionError），进程池必须避开。"""
    import multiprocessing as mp
    return bool(mp.current_process().daemon)


# auto 的进程池门槛：低于这个规模，进程启动 + pickle 开销会吃掉并行收益（实测 4 组时更慢）
PROCESS_MIN_GROUPS = 8
PROCESS_MIN_LINES = 5000

# 显式指定进程池启动方式：默认 spawn，避免多线程进程里 fork 的 DeprecationWarning / 死锁风险
PROCESS_START_METHOD = "spawn"


def _resolve_process_start_method(raw: Any) -> Tuple[str, str]:
    """校验并解析进程池 start method，返回 (method, note)。"""
    import multiprocessing as mp
    method = str(raw or PROCESS_START_METHOD).strip().lower()
    valid = set(mp.get_all_start_methods())
    if method not in ("fork", "spawn", "forkserver"):
        msg = f"未知 start_method={method!r}，已改用 {PROCESS_START_METHOD}"
        warnings.warn(msg, RuntimeWarning, stacklevel=3)
        return PROCESS_START_METHOD, msg
    if method not in valid:
        msg = f"当前平台不支持 start_method={method!r}，已改用 {PROCESS_START_METHOD}"
        warnings.warn(msg, RuntimeWarning, stacklevel=3)
        return PROCESS_START_METHOD, msg
    return method, ""


def _pick_group_executor(mode: str, has_llm: bool, groups: List[Dict[str, Any]],
                         diffs: Dict[str, FileDiff]) -> Tuple[str, str]:
    """选组级执行器，返回 (executor, note)；note 写进 stats.executor_note，便于对账。"""
    if has_llm:
        note = "llm_review 回调不可跨进程 pickle，已改用线程池" if mode == "process" else ""
        return "thread", note
    if mode == "thread":
        return "thread", ""
    if _in_daemonic_process():
        return "thread", "daemonic 进程内不能创建子进程，已改用线程池"
    if mode == "process":
        return "process", ""
    lines = sum(fd.changed_lines for fd in diffs.values())
    if len(groups) >= PROCESS_MIN_GROUPS and lines >= PROCESS_MIN_LINES:
        return "process", ""
    return "thread", "变更集较小（组数或行数未达进程池门槛），auto 用线程池"


def _run_group_process(payload: Tuple[str, Dict[str, Any], Dict[str, FileDiff],
                                  List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """进程池 worker：只跑确定性检查。参数必须可 pickle（root 用字符串）。"""
    root_s, group, diffs, layers = payload
    root = Path(root_s)
    out: List[Dict[str, Any]] = []
    gd = {x: diffs[x] for x in group["files"] if x in diffs}
    for fd in gd.values():
        out.extend(_check_file(fd, root, collect_checks(fd.path, layers)))
    return out


# ═══════════════════════════════════════════ 入口
def review(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """`reviewer/review`：变更集 → 过滤 → 分组 → 检查 → 锚定 → 去噪 → 回执。

    params
    ------
    repo_root   必填
    mode        workspace（默认）/ commit / range
    base        commit 的 sha，或 range 的起点
    head        range 的终点，默认 HEAD
    rules       显式规则层（dict），优先级最高
    grouper     可选：语义分组回调（模型）
    llm_review  可选：语义评审回调，签名 (group, diffs) -> [finding]
    concurrency 可选：组级并行 worker 数，默认 4
    executor    可选：auto（默认：确定性检查走进程池，有 llm_review 走线程池）/
                process / thread / serial
    start_method 可选：进程池启动方式 spawn（默认）/ fork / forkserver
    session_path 可选：JSONL 事件流落盘位置
    """
    t0 = time.time()
    params = params or {}
    root = _repo_root(params)
    if root is None:
        return {"ok": False, "verdict": "suspect", "action": "review",
                "error": "no_repo_root",
                "findings": [{"code": "no_repo_root", "severity": "error",
                              "message": "review 需要 repo_root（被审仓目录）",
                              "path": "", "where": "", "start_line": 0,
                              "existing_code": ""}],
                "counts": {"error": 1, "warn": 0, "info": 0}, "stats": {}}

    mode = params.get("mode") or ("since" if params.get("since")
                                  else ("range" if params.get("base") else "workspace"))
    commits: List[Dict[str, Any]] = []
    if mode == "since":
        files, why, commits = collect_since(root, params.get("since") or "today",
                                            params.get("head") or "HEAD",
                                            bool(params.get("include_workspace")))
    else:
        files, why = collect_changes(root, mode, params.get("base") or "",
                                     params.get("head") or "HEAD")
    if why in _HARD_WINDOW_ERRORS:
        detail = _WINDOW_ERROR_MESSAGES.get(why, why)
        return {"ok": False, "verdict": "fail", "decision": "fail",
                "action": "review", "mode": mode, "error": why,
                "findings": [{"code": why, "severity": "error",
                              "message": f"无法评审变更集：{detail}",
                              "path": "", "where": "", "start_line": 0,
                              "existing_code": ""}],
                "counts": {"error": 1, "warn": 0, "info": 0},
                "notes": [detail], "stats": {}}
    layers = load_rule_layers(root, params.get("rules"))
    conf = next((l for l in layers if l.get("include") or l.get("exclude")), DEFAULT_CONF)

    session = params.get("session_path")
    def emit(**ev: Any) -> None:
        if not session:
            return
        with open(session, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 3), "mode": mode, **ev},
                                ensure_ascii=False) + "\n")

    emit(event="diff", files=len(files), paths=[f.path for f in files], reason=why,
         commits=[c["short"] for c in commits])
    kept, excluded = six_gate_filter(files, conf)
    emit(event="filter", kept=[f.path for f in kept], excluded=excluded)
    diffs = {f.path: f for f in kept}

    rules_by_file: Dict[str, Dict[str, Any]] = {}
    for fd in kept:
        r = resolve_rule(fd.path, layers)
        rules_by_file[fd.path] = r
        emit(event="rule", path=fd.path, layer=r["layer"], pattern=r["pattern"])

    groups = group_files(kept, params.get("grouper"))
    emit(event="grouping", groups=[{"id": g["id"], "files": g["files"],
                                    "origin": g["origin"]} for g in groups])

    llm = params.get("llm_review")
    llm_note = ""
    workers = max(1, min(int(params.get("concurrency") or 4), len(groups) or 1))
    executor_mode = str(params.get("executor") or "auto").strip().lower()
    if executor_mode not in ("auto", "process", "thread", "serial"):
        warnings.warn(f"未知 executor={executor_mode!r}，已按 auto 处理",
                      RuntimeWarning, stacklevel=2)
        executor_mode = "auto"

    def run_group(g: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
        """一个组的工作单元：确定性检查 + 可选语义回调。组之间互不共享状态。"""
        gd = {x: diffs[x] for x in g["files"] if x in diffs}
        out: List[Dict[str, Any]] = []
        for fd in gd.values():
            out.extend(_check_file(fd, root, collect_checks(fd.path, layers)))
        extra: List[Dict[str, Any]] = []
        note = ""
        if callable(llm):
            try:
                for f in (llm(g, gd) or []):
                    if isinstance(f, dict) and f.get("path"):
                        extra.append({**f, "origin": "llm"})
            except Exception as exc:          # 单组语义失败不影响其他组
                note = f"llm_review 失败（组 {g['id']}）：{exc}"
        return out, extra, note

    findings: List[Dict[str, Any]] = []
    extras: List[Dict[str, Any]] = []
    has_llm = callable(llm)
    executor_note = ""
    process_start_method = ""
    if len(groups) > 1 and workers > 1 and executor_mode != "serial":
        group_executor, executor_note = _pick_group_executor(executor_mode, has_llm,
                                                             groups, diffs)
        if group_executor == "process":
            # 每组只带自己的 diff：整份 diffs 重复 pickle 会让并行收益被序列化吃掉
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor
            process_start_method, sm_note = _resolve_process_start_method(
                params.get("start_method"))
            if sm_note:
                executor_note = f"{executor_note}；{sm_note}" if executor_note else sm_note
            payloads = [(str(root), g, {x: diffs[x] for x in g["files"] if x in diffs}, layers)
                        for g in groups]
            with ProcessPoolExecutor(max_workers=workers,
                                     mp_context=mp.get_context(process_start_method)) as pool:
                for out in pool.map(_run_group_process, payloads):   # map 保序 -> 结果确定
                    findings.extend(out)
        else:
            # 语义回调不可跨进程 pickle；daemon 进程也不能建子进程，统一走线程。
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for out, extra, note in pool.map(run_group, groups):   # map 保序 -> 结果确定
                    findings.extend(out)
                    extras.extend(extra)
                    if note:
                        llm_note = note
            group_executor = "thread"
    else:
        for g in groups:
            out, extra, note = run_group(g)
            findings.extend(out)
            extras.extend(extra)
            if note:
                llm_note = note
        group_executor = "serial"

    if llm and not callable(llm):
        llm_note = "llm_review 不是可调用对象"
    if not llm:
        llm_note = "未配置 llm_review 回调（0 token 模式，仅确定性检查）"

    findings, dropped = drop_unfounded(findings + extras, diffs)
    proof_rerun = bool(params.get("rerun_proof"))
    findings, proof_dropped, unverified = proof_gate(
        findings, root, proof_rerun, int(params.get("proof_timeout_s") or 60))
    dropped = list(dropped) + proof_dropped
    for f in unverified:                    # 字段齐但没重跑：保留可读，不进 verdict
        f["soft"] = True
    # unverified 也要进入 anchored/返回结果，否则 --llm 但未 --rerun-proof 时
    # 所有语义发现会被静默丢掉；soft=True 仍然保证不计入 verdict。
    findings = findings + unverified
    anchored = [anchor(f, diffs[f["path"]], root) for f in findings
                if f.get("path") in diffs and f.get("origin") != "llm"]
    anchored += [anchor(f, diffs[f["path"]], root) for f in findings
                 if f.get("origin") == "llm" and f.get("path") in diffs]
    for f in anchored:
        f["where"] = f"{f['path']}:{f['start_line']}" if f["start_line"] else f["path"]
        f["evidence"] = {"existing_code": f.get("existing_code", ""),
                         "anchor": f.get("anchor")}

    anchored.sort(key=lambda f: (f.get("path") or "", f.get("start_line") or 0,
                                 f.get("code") or ""))
    hard = [f for f in anchored if not f.get("soft")]
    counts = {"error": sum(1 for f in hard if f["severity"] == "error"),
              "warn": sum(1 for f in hard if f["severity"] == "warn"),
              "info": sum(1 for f in hard if f["severity"] == "info")}
    verdict = "fail" if counts["error"] else ("suspect" if counts["warn"] else "pass")
    unanchored = sum(1 for f in anchored if not f["start_line"])

    emit(event="result", verdict=verdict, counts=counts,
         unanchored=unanchored, dropped=len(dropped))
    note_parts = []
    if why:
        note_parts.append(why)
    if not files:
        note_parts.append("没有变更（工作区干净、基线为空，或时间窗内没有提交）")
    note_parts.append(llm_note)
    if proof_dropped or unverified:
        note_parts.append(
            f"语义结论证据门槛：丢弃 {len(proof_dropped)} 条（无证明/未复现），"
            f"{len(unverified)} 条未重跑（soft，不计 verdict）")

    return {
        "ok": True, "action": "review", "mode": mode,
        "verdict": verdict, "decision": verdict,
        "counts": counts,
        "findings": anchored,
        "dropped": dropped,
        "files": [{"path": f.path, "status": f.status, "changed_lines": f.changed_lines,
                   "rule_layer": rules_by_file.get(f.path, {}).get("layer")} for f in kept],
        "excluded": excluded,
        "groups": groups,
        "unanchored": unanchored,
        "notes": note_parts,
        "commits": commits,
        "stats": {"files": len(files), "reviewed": len(kept),
                  "groups": len(groups), "findings": len(anchored),
                  "dropped": len(dropped), "unanchored": unanchored,
                  "proof": {"rerun": proof_rerun,
                            "verified": sum(1 for f in anchored
                                            if (f.get("proof") or {}).get("verified")),
                            "unverified": len(unverified),
                            "dropped": len(proof_dropped)},
                  "group_workers": workers,
                  "group_executor": group_executor,
                  "process_start_method": process_start_method,
                  "executor_note": executor_note,
                  "elapsed_s": round(time.time() - t0, 2)},
    }


# ── 三段式：plan（列出组）→ 每组一次 review_group（可 foreach 扇出）→ merge
def _resolve_window(params: Dict[str, Any], root: Path
                    ) -> Tuple[List[FileDiff], str, List[Dict[str, Any]], str]:
    """把 mode/base/since 归一成 (files, why, commits, mode)。三段式各段都用它，保证同一口径。"""
    mode = params.get("mode") or ("since" if params.get("since")
                                  else ("range" if params.get("base") else "workspace"))
    if mode == "since":
        files, why, commits = collect_since(root, params.get("since") or "today",
                                            params.get("head") or "HEAD",
                                            bool(params.get("include_workspace")))
        return files, why, commits, mode
    files, why = collect_changes(root, mode, params.get("base") or "",
                                 params.get("head") or "HEAD")
    return files, why, [], mode


def plan_review(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
                ) -> Dict[str, Any]:
    """`reviewer/plan`：只做"审谁、怎么分组"，不跑检查（便宜，可单独给 preview）。"""
    params = params or {}
    root = _repo_root(params)
    if root is None:
        return {"ok": False, "action": "plan", "groups": [], "error": "no_repo_root"}
    files, why, commits, mode = _resolve_window(params, root)
    if why in _HARD_WINDOW_ERRORS:
        return {"ok": False, "action": "plan", "groups": [], "error": why,
                "mode": mode, "commits": commits, "notes": [why], "stats": {}}
    layers = load_rule_layers(root, params.get("rules"))
    conf = next((l for l in layers if l.get("include") or l.get("exclude")), DEFAULT_CONF)
    kept, excluded = six_gate_filter(files, conf)
    groups = group_files(kept, params.get("grouper"))
    snapshot_hash = _window_fingerprint(kept, root)
    for g in groups:                       # 组里带上 mode 口径，下游不用再猜
        g["mode"] = mode
        g["base"] = params.get("base") or ""
        g["head"] = params.get("head") or "HEAD"
        g["since"] = params.get("since") or ""
        g["include_workspace"] = bool(params.get("include_workspace"))
        g["snapshot_hash"] = snapshot_hash
    # 拓扑由数据决定，不写死在角色配置里：分片数 = 组数，归并必须单独一步
    topology = {
        "shards": len(groups),
        "merge": "separate_step" if groups else "none",
        "max_parallel": min(int(params.get("max_parallel") or 4), len(groups) or 1),
        "reason": "分片数来自本次分组结果，不是 instances；instances 只是并发容量",
    }
    return {"ok": True, "action": "plan", "mode": mode, "commits": commits,
            "groups": groups, "excluded": excluded, "topology": topology,
            "snapshot_hash": snapshot_hash,
            "notes": [why] if why else [],
            "stats": {"files": len(files), "reviewed": len(kept), "groups": len(groups)}}


def review_group(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
                 ) -> Dict[str, Any]:
    """`reviewer/review_group`：只审给定的一组文件。无共享状态，可并行扇出。"""
    params = params or {}
    root = _repo_root(params)
    raw_files = params.get("files")
    if isinstance(raw_files, str):
        want = {raw_files} if raw_files else set()
    elif isinstance(raw_files, (list, tuple, set)):
        want = {str(x) for x in raw_files if str(x)}
    else:
        want = set()
    if root is None or not want:
        return {"ok": False, "action": "group", "findings": [],
                "counts": {"error": 0, "warn": 0, "info": 0},
                "error": "no_repo_root" if root is None else "no_files"}
    t0 = time.time()
    files, why, commits, mode = _resolve_window(params, root)
    if why in _HARD_WINDOW_ERRORS:
        return {"ok": False, "action": "group", "group_id": params.get("group_id"),
                "findings": [], "counts": {"error": 0, "warn": 0, "info": 0},
                "error": why, "files": sorted(want), "notes": [why]}
    layers = load_rule_layers(root, params.get("rules"))
    conf = next((l for l in layers if l.get("include") or l.get("exclude")), DEFAULT_CONF)
    kept, _ = six_gate_filter(files, conf)
    expected_hash = params.get("snapshot_hash") or params.get("window_hash") or ""
    actual_hash = _window_fingerprint(kept, root)
    if expected_hash and expected_hash != actual_hash:
        return {"ok": False, "action": "group", "group_id": params.get("group_id"),
                "findings": [], "counts": {"error": 0, "warn": 0, "info": 0},
                "error": "diff_changed", "files": sorted(want),
                "snapshot_hash": actual_hash,
                "notes": ["评审窗口在 plan 之后发生变化（文件/行/内容漂移），本次组作废"]}
    allowed = {f.path for f in kept}
    diffs = {f.path: f for f in files
             if f.path in want and f.path in allowed}
    findings: List[Dict[str, Any]] = []
    for fd in diffs.values():
        findings.extend(_check_file(fd, root, collect_checks(fd.path, layers)))
    note = ""
    llm = params.get("llm_review")
    if callable(llm):
        try:
            for f in (llm({"id": params.get("group_id") or "g", "files": sorted(want)},
                          diffs) or []):
                if isinstance(f, dict) and f.get("path"):
                    findings.append({**f, "origin": "llm"})
        except Exception as exc:           # 单组失败不拖垮整批
            note = f"llm_review 失败：{exc}"
    elif llm:
        note = "llm_review 不是可调用对象"
    kept, dropped = drop_unfounded(findings, diffs)
    kept, proof_dropped, unverified = proof_gate(
        kept, root, bool(params.get("rerun_proof")),
        int(params.get("proof_timeout_s") or 60))
    dropped = list(dropped) + proof_dropped
    for f in unverified:
        f["soft"] = True
    # 与 review() 一致：未重跑证明的语义发现保留为 soft，不能静默丢掉
    kept = kept + unverified
    anchored = [anchor(f, diffs[f["path"]], root) for f in kept]
    anchored.sort(key=lambda f: (f.get("path") or "", f.get("start_line") or 0,
                                 f.get("code") or ""))
    for f in anchored:
        f["where"] = f"{f['path']}:{f['start_line']}" if f["start_line"] else f["path"]
        f["evidence"] = {"existing_code": f.get("existing_code", ""),
                         "anchor": f.get("anchor")}
    hard = [f for f in anchored if not f.get("soft")]
    counts = {"error": sum(1 for f in hard if f["severity"] == "error"),
              "warn": sum(1 for f in hard if f["severity"] == "warn"),
              "info": sum(1 for f in hard if f["severity"] == "info")}
    return {"ok": True, "action": "group", "group_id": params.get("group_id"),
            "mode": mode, "files": sorted(want), "commits": commits,
            "findings": anchored, "dropped": dropped, "counts": counts,
            "unanchored": sum(1 for f in anchored if not f["start_line"]),
            "stats": {"files": len(diffs), "findings": len(anchored),
                      "elapsed_s": round(time.time() - t0, 3)},
            "notes": [note] if note else []}


def merge_review(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
                 ) -> Dict[str, Any]:
    """`reviewer/merge`：把各组的 findings 去重合并成一次评审回执（verdict 在此定）。"""
    params = params or {}
    items = params.get("groups") or []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        items = [items]
    plan = params.get("plan")
    plan_missing = not isinstance(plan, dict)
    if plan_missing:
        plan = None
    plan_failed = bool(plan and plan.get("ok") is False)
    planned = plan.get("groups") if isinstance(plan, dict) else None
    plan_shape_bad = False
    if isinstance(plan, dict) and not plan_failed:
        if plan.get("ok") is not True or not isinstance(planned, list):
            plan_shape_bad = True
    raw_groups = planned if isinstance(planned, list) else []
    expected_ids: List[str] = []
    for g in raw_groups:
        if not isinstance(g, dict):
            plan_shape_bad = True
            continue
        gid = g.get("id")
        if (isinstance(gid, bool) or not isinstance(gid, (str, int))
                or not str(gid).strip()):
            plan_shape_bad = True
            continue
        expected_ids.append(str(gid).strip())
    dup_plan_ids = sorted({gid for gid in expected_ids
                           if expected_ids.count(gid) > 1})
    plan_invalid = (plan_missing or plan_shape_bad
                    or bool(dup_plan_ids) or len(expected_ids) != len(raw_groups))
    findings: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    notes: List[str] = []
    commits: List[Dict[str, Any]] = []
    failed: List[Any] = []
    seen_ids: set[str] = set()
    dup_result_ids: List[str] = []
    for it in items:
        r = it.get("result") if isinstance(it, dict) and "result" in it else it
        if not isinstance(r, dict):
            failed.append(None)
            continue
        gid_raw = r.get("group_id")
        gid = (None if gid_raw in (None, "")
               else (str(gid_raw).strip() or None))
        if gid is not None:
            if gid in seen_ids and gid not in dup_result_ids:
                dup_result_ids.append(gid)
            seen_ids.add(gid)
        if not r.get("ok"):
            failed.append(gid)
            continue
        findings.extend(r.get("findings") or [])
        dropped.extend(r.get("dropped") or [])
        notes.extend(r.get("notes") or [])
        commits = commits or (r.get("commits") or [])
    missing = [gid for gid in dict.fromkeys(expected_ids) if gid not in seen_ids]
    unexpected_ids = (sorted(seen_ids - set(expected_ids))
                      if not plan_invalid and not plan_failed else [])
    incomplete = (plan_invalid or plan_failed or bool(failed)
                  or bool(missing) or bool(dup_result_ids)
                  or bool(unexpected_ids))
    if plan_missing:
        notes.append("缺少评审计划（plan），无法确认分片是否完整")
    elif plan_shape_bad:
        notes.append("评审计划格式非法（需 ok=true 且 groups 为含唯一 id 的数组）")
    if dup_plan_ids:
        notes.append(f"评审计划含重复 group id：{dup_plan_ids}")
    if plan_failed:
        notes.append("评审计划失败，变更集未完整评审")
    if failed:
        notes.append(f"评审分片失败：{failed}")
    if missing:
        notes.append(f"评审分片缺失：{missing}")
    if dup_result_ids:
        notes.append(f"评审分片重复：{dup_result_ids}")
    if unexpected_ids:
        notes.append(f"评审分片不在计划中：{unexpected_ids}")
    proof_dropped: List[Dict[str, Any]] = []
    kept_all: List[Dict[str, Any]] = []
    for f in findings:
        if f.get("origin") == "llm" and _proof_missing(f):
            proof_dropped.append({**f, "drop_reason": "no_proof"})
        else:
            kept_all.append(f)
    findings = kept_all
    dropped.extend(proof_dropped)
    if proof_dropped:
        notes.append(f"语义结论缺证明已丢弃：{len(proof_dropped)} 条")
    seen, uniq = set(), []
    for f in findings:
        key = (f.get("code"), f.get("path"), f.get("start_line"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(f)
    if incomplete:
        uniq.append({"code": "review_incomplete", "severity": "warn",
                     "message": "评审不完整：" + "；".join(
                         x for x in (
                             "缺少 plan" if plan_missing else "",
                             "plan 格式非法" if plan_shape_bad else "",
                             f"计划重复组 {dup_plan_ids}" if dup_plan_ids else "",
                             "plan 失败" if plan_failed else "",
                             f"失败组 {failed}" if failed else "",
                             f"缺失组 {missing}" if missing else "",
                             f"重复分片 {dup_result_ids}" if dup_result_ids else "",
                             f"计划外分片 {unexpected_ids}" if unexpected_ids else "",
                         ) if x),
                     "path": "", "where": "review", "start_line": 0,
                     "existing_code": "", "soft": False})
    uniq.sort(key=lambda f: (f.get("path") or "", f.get("start_line") or 0,
                             f.get("code") or ""))
    hard = [f for f in uniq if not f.get("soft")]
    counts = {"error": sum(1 for f in hard if f["severity"] == "error"),
              "warn": sum(1 for f in hard if f["severity"] == "warn"),
              "info": sum(1 for f in hard if f["severity"] == "info")}
    verdict = "fail" if counts["error"] else ("suspect" if counts["warn"] else "pass")
    return {"ok": True, "action": "merge", "mode": params.get("mode") or "",
            "verdict": verdict, "decision": verdict, "counts": counts,
            "findings": uniq, "dropped": dropped, "commits": commits,
            "groups": len([i for i in items if isinstance(i, dict)]),
            "complete": not incomplete, "plan_failed": plan_failed,
            "failed_groups": failed, "missing_groups": missing,
            "unexpected_groups": unexpected_ids,
            "notes": [n for n in dict.fromkeys(notes) if n],
            "unanchored": sum(1 for f in uniq if not f["start_line"]),
            "stats": {"groups": len(items), "findings": len(uniq),
                      "dropped": len(dropped),
                      "unanchored": sum(1 for f in uniq if not f["start_line"])}}


def merge_into_audit(audit: Dict[str, Any], code: Dict[str, Any]) -> Dict[str, Any]:
    """把评审结论并进审计回执：保持 gate/report 不用改就能看到。"""
    if not isinstance(code, dict):
        return audit
    out = dict(audit or {})
    findings = list(out.get("findings") or [])
    existing = {(f.get("code"), f.get("where")) for f in findings if isinstance(f, dict)}
    code_findings = list(code.get("findings") or [])
    if code.get("ok") is False or code.get("error"):
        reason = code.get("error") or "review ok=false"
        if not any(isinstance(f, dict) and f.get("code") == "review_failed"
                   for f in code_findings):
            code_findings.insert(0, {
                "code": "review_failed", "severity": "error",
                "message": f"代码评审未完成：{reason}",
                "where": "review", "existing_code": ""})
    added = 0
    for f in code_findings:
        if not isinstance(f, dict):
            continue
        key = (f.get("code"), f.get("where"))
        if key in existing:
            continue
        findings.append(f)
        existing.add(key)
        added += 1
    out["findings"] = findings
    hard = [f for f in findings if isinstance(f, dict) and not f.get("soft")]
    counts = {"error": sum(1 for f in hard if f.get("severity") == "error"),
              "warn": sum(1 for f in hard if f.get("severity") == "warn"),
              "info": sum(1 for f in hard if f.get("severity") == "info"),
              "soft": len(findings) - len(hard)}
    sev = "info"
    for f in hard:
        s = str(f.get("severity") or "info")
        if s == "error":
            sev = "error"
            break
        if s == "warn":
            sev = "warn"
    by_counts = "fail" if sev == "error" else ("suspect" if sev == "warn" else "pass")
    rank = {"pass": 0, "suspect": 1, "fail": 2}
    old_v = str(out.get("verdict") or out.get("decision") or "pass")
    code_v = str(code.get("verdict") or code.get("decision") or "pass")
    final = max((old_v, code_v, by_counts), key=lambda v: rank.get(v, 0))
    out["counts"] = counts
    out["severity"] = ("error" if final == "fail" else
                       "warn" if final == "suspect" and sev == "info" else sev)
    out["verdict"] = final
    out["decision"] = final
    out["review_merged"] = added
    return out


# ═══════════════════════════════════════════ 注册 + CLI
def run_action(action: str, params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
               ) -> Dict[str, Any]:
    if action in ("review", "diff", "pr"):
        return review(params, ctx)
    if action in ("plan", "groups"):
        return plan_review(params, ctx)
    if action in ("group", "review_group"):
        return review_group(params, ctx)
    if action in ("merge", "merge_review"):
        return merge_review(params, ctx)
    raise ValueError(f"reviewer 不支持的动作：{action}")


REVIEW_ACTIONS: Tuple[str, ...] = ("review", "plan", "review_group", "merge")


def register(runtime: Any, capability: str = "reviewer") -> None:
    """把 `reviewer/review` 挂到一个 Agent 上（框架注册，项目只声明角色）。"""
    for action in REVIEW_ACTIONS:
        runtime.add_handler(capability, action,
                            (lambda a: (lambda p, c: run_action(a, p, c)))(action))


def _print_report(out: Dict[str, Any], json_mode: bool, label: str = "") -> None:
    if json_mode:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    head = f"[{out['verdict'].upper()}]"
    if label:
        head += f" {label}"
    print(f"{head} {out['stats'].get('reviewed', 0)} 文件 / "
          f"{len(out.get('findings') or [])} 条发现（error {out['counts']['error']}、"
          f"warn {out['counts']['warn']}、未定位 {out.get('unanchored', 0)}）")
    if out.get("commits"):
        print(f"  时间窗内 {len(out['commits'])} 个提交：")
        for c in out["commits"][:12]:
            print(f"    {c['short']} {c['date']} {c['subject']}")
    for f in out.get("findings") or []:
        where = f.get("where") or f.get("path") or "(未知位置)"
        print(f"  {where:<34} {str(f.get('severity')):<5} {str(f.get('code')):<16} "
              f"{f.get('message')}")
    for n in out.get("notes") or []:
        print(f"  note: {n}")


def _preview(repo: Path, params: Dict[str, Any]) -> int:
    mode = params.get("mode") or ("since" if params.get("since")
                                  else ("range" if params.get("base") else "workspace"))
    if mode == "since":
        files, why, commits = collect_since(repo, params.get("since") or "today",
                                           params.get("head") or "HEAD",
                                           bool(params.get("include_workspace")))
    else:
        files, why = collect_changes(repo, mode, params.get("base") or "",
                                     params.get("head") or "HEAD")
        commits = []
    layers = load_rule_layers(repo, params.get("rules"))
    conf = next((l for l in layers if l.get("include") or l.get("exclude")), DEFAULT_CONF)
    kept, excluded = six_gate_filter(files, conf)
    tag = f"{len(commits)} 个提交" if commits else "变更"
    print(f"会审 {len(kept)} / {tag} {len(files)} 文件" + (f"（{why}）" if why else ""))
    for f in kept:
        print(f"  {f.path:<40} {f.status}  {f.changed_lines:>5} 行")
    for x in excluded:
        print(f"  排除 {x['path']:<36} {x['reason']:<14} {x['detail']}")
    print("tokens = 0")
    return 0


# ── 审查时的“要不要开大模型”选项
# 交互终端未指定时先问一句；CI/非交互默认不开（不阻塞、0 token）。
LLM_MODE_ENV = "MULTI_AGENT_REVIEW_LLM"      # on / off / ask，供非交互环境固定默认
SEMANTIC_SYSTEM = (
    "你是代码评审的对抗者。只报你能用运行证明的问题，不报风格、命名、结构偏好。"
    "每条必须给出 proof.command（在被审仓根目录可直接执行）与 proof.output（实际输出片段）。"
    "没有证据就不要报。输出 JSON 数组，字段：path, start_line, severity(error|warn|info), "
    "code, message, existing_code, proof{command,output}。没有发现问题返回 []。")


def _llm_mode(args: Any) -> str:
    """返回 on/off/ask：显式参数 > 环境变量 > 交互终端(ask) > 默认 off。"""
    if getattr(args, "llm", False):
        return "on"
    if getattr(args, "no_llm", False):
        return "off"
    env = (os.environ.get(LLM_MODE_ENV) or "").strip().lower()
    if env in ("on", "off", "ask"):
        return env
    try:
        return "ask" if sys.stdin.isatty() and sys.stdout.isatty() else "off"
    except (AttributeError, ValueError):
        return "off"


def _ask_llm(stdin: Any = None, out: Any = None) -> bool:
    """交互选项：默认 1（不开）。EOF/空输入/直接回车都按默认。"""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = out if out is not None else sys.stderr
    out_stream.write(
        "审查模式：\n"
        "  [1] 只用确定性规则（0 token，默认）\n"
        "  [2] 开大模型增强（语义评审；每条结论要有可复现证据，会吃 token）\n"
        "选择 [1/2]（回车=1）: ")
    out_stream.flush()
    try:
        ans = str(in_stream.readline() or "").strip()
    except (EOFError, KeyboardInterrupt):
        ans = ""
    return ans == "2"


def _semantic_chunks(diffs: Dict[str, FileDiff], limit_chars: int = 6000) -> str:
    parts: List[str] = []
    for path, fd in diffs.items():
        rows = [text for _, text in fd.added()][:200]
        if rows:
            parts.append(f"### {path}\n" + "\n".join(rows))
    return "\n\n".join(parts)[:limit_chars]


def _parse_json_array(text: Any) -> List[Dict[str, Any]]:
    raw = str(text or "")
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def _make_llm_review() -> Callable[[Dict[str, Any], Dict[str, FileDiff]], List[Dict[str, Any]]]:
    """构造 llm_review 回调；模型出错就叫，不静默退回确定性检查。"""
    from . import llm as llm_mod            # 局部导入：不开增强时不加载模型层

    def caller(_group: Dict[str, Any], diffs: Dict[str, FileDiff]) -> List[Dict[str, Any]]:
        prompt = _semantic_chunks(diffs) + "\n\n按上面的规则输出 JSON 数组。"
        out = llm_mod.chat({"prompt": prompt, "system": SEMANTIC_SYSTEM,
                            "caller": "reviewer/review"})
        if out.get("degraded") or not out.get("ok"):
            raise RuntimeError(out.get("reason") or "模型调用失败")
        return [f for f in _parse_json_array(out.get("text")) if f.get("path")]
    return caller


def _main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI：`--repo` 可重复（一次扫多个仓），`--today`/`--since` 扫时间窗内的提交。"""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m multi_agent.integrations.code_review")
    ap.add_argument("--repo", action="append", default=None,
                    help="被审仓目录，可重复：--repo a --repo b")
    ap.add_argument("--from", dest="base", default="")
    ap.add_argument("--to", dest="head", default="HEAD")
    ap.add_argument("--since", default="", help="today / yesterday / 7d / YYYY-MM-DD")
    ap.add_argument("--today", action="store_true", help="等价 --since today")
    ap.add_argument("--include-workspace", action="store_true",
                    help="时间窗模式下一并审未提交改动")
    ap.add_argument("--mode", default="",
                    choices=["", "workspace", "commit", "range", "since"])
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--rule", default="")
    ap.add_argument("--session", default="")
    ap.add_argument("--concurrency", type=int, default=4,
                    help="组级并行 worker 数（默认 4）")
    ap.add_argument("--executor", default="auto",
                    choices=["auto", "process", "thread", "serial"],
                    help="组级并行方式：auto 按规模选进程/线程池")
    ap.add_argument("--start-method", default="spawn",
                    choices=["spawn", "fork", "forkserver"],
                    help="进程池启动方式（默认 spawn，避免多线程 fork 告警）")
    mode_group = ap.add_mutually_exclusive_group()
    mode_group.add_argument("--llm", action="store_true",
                            help="开大模型增强（语义评审；每条结论需带 proof）")
    mode_group.add_argument("--no-llm", action="store_true",
                            help="只用确定性规则（CI 默认）")
    ap.add_argument("--ask-llm", action="store_true", help="交互询问是否开增强")
    ap.add_argument("--rerun-proof", action="store_true",
                    help="重跑模型给的证明命令，对得上才计入 verdict（默认只标 soft）")
    args = ap.parse_args(list(argv) if argv is not None else None)

    repos = [Path(x) for x in (args.repo or ["."])]
    since = args.since or ("today" if args.today else "")
    params: Dict[str, Any] = {"mode": args.mode or "", "base": args.base,
                              "head": args.head, "since": since,
                              "concurrency": max(1, args.concurrency),
                              "executor": args.executor,
                              "start_method": args.start_method,
                              "include_workspace": bool(args.include_workspace)}
    if args.rule:
        try:
            params["rules"] = json.loads(Path(args.rule).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"规则文件读不了：{exc}")
            return 2
    if args.session:
        params["session_path"] = args.session

    llm_mode = "ask" if args.ask_llm else _llm_mode(args)
    if llm_mode == "ask":
        llm_mode = "on" if _ask_llm() else "off"
    if llm_mode == "on":
        from . import llm as llm_mod
        info = llm_mod.status()
        if not info.get("ready_profiles"):
            print("没有可用的模型端点：" + str(info.get("hint") or ""), file=sys.stderr)
            print("要么配好 config/llm.json / LLM_TOKEN，要么加 --no-llm 只跑确定性检查。",
                  file=sys.stderr)
            return 2
        params["llm_review"] = _make_llm_review()
        params["rerun_proof"] = bool(args.rerun_proof)
        print("已开大模型增强：语义结论必须带 proof；未加 --rerun-proof 时标 soft、不计 verdict。",
              file=sys.stderr)

    exit_code = 0
    collected: List[Dict[str, Any]] = []
    for repo in repos:
        label = str(repo) if len(repos) > 1 else ""
        if len(repos) > 1 and not args.json:
            print(f"===== {repo} =====")
        if args.preview:
            exit_code |= _preview(repo, params)
            continue
        out = review({**params, "repo_root": str(repo)})
        out["repo"] = str(repo)
        if len(repos) > 1 and args.json:
            collected.append(out)                 # 多仓 JSON 必须是数组，不能是两段对象
        else:
            _print_report(out, args.json, label)
        if (out.get("verdict") != "pass" or out.get("ok") is False
                or out.get("complete") is False):
            exit_code = 1
    if collected:
        print(json.dumps(collected, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(_main())
