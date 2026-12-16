"""Harness profile：把「Agent 外壳」从散落的常量，变成一份可快照、可 diff 的配置对象。

为什么单独一层
--------------
外壳（步骤顺序、prompt 片段、规则表引用、工具白名单、护栏预设、阈值）现在散在
coordinator、config/*.json、skills 规则表里。要问「上周那版为什么跑得好」，只能翻
git log 拼；要让两个版本在同一任务上对照，也拼不出来。

profile 把它们收成一个对象，但**只收能安全改的那部分**：

- 收：步骤顺序、prompt 片段、规则表引用、工具白名单、护栏预设、阈值、备注；
- 不收：任何 Python 实现。代码改动仍走 PR/CI，不在运行期自改。

版本化 ≠ 运行日志
-----------------
profile 是**配置的版本**，不随运行次数增长：跑一百次也只有同一份。
运行产物（轨迹、artifact）不属于 profile；经验条目另有经验库管（``experience.py``）。

三条纪律
--------
1. ``apply(patch)`` 返回**新对象**，原对象（H₀）永远不被改——这就是「强制回滚 H₀」
   在代码层的落法：每个任务从 ``baseline`` 起，候选只是它的副本。
2. ``fingerprint()`` 只由内容决定，同样的内容在任何机器上算出同样的值。
3. 加载失败一律报错，不静默补默认值——缺字段的 profile 比没有更危险。
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

#: 参与 fingerprint/diff 的字段（顺序即 diff 输出顺序）
FIELDS = ("project", "steps", "prompts", "rules_ref", "tools",
          "guard_preset", "limits", "notes")

PROFILE_FILE = "profile.json"
MANIFEST_FILE = "manifest.json"


class ProfileError(ValueError):
    """profile 内容不合法（缺字段、类型不对、目录里没有 profile.json）。"""


def _canonical(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass
class HarnessProfile:
    """一份外壳配置。``profile_id`` 是人的名字，``fingerprint()`` 是内容的名字。"""

    profile_id: str
    project: str = ""
    steps: List[str] = field(default_factory=list)
    prompts: Dict[str, str] = field(default_factory=dict)
    rules_ref: str = ""
    tools: List[str] = field(default_factory=list)
    guard_preset: str = "strict"
    limits: Dict[str, float] = field(default_factory=dict)
    notes: str = ""

    def __post_init__(self) -> None:
        if not str(self.profile_id or "").strip():
            raise ProfileError("profile_id 不能为空")
        self.steps = [str(s) for s in (self.steps or [])]
        self.prompts = {str(k): str(v) for k, v in (self.prompts or {}).items()}
        self.tools = [str(t) for t in (self.tools or [])]
        self.limits = {str(k): float(v) for k, v in (self.limits or {}).items()}

    # ---------- 序列化 ----------
    def to_dict(self) -> Dict[str, Any]:
        return {"profile_id": self.profile_id, **{f: getattr(self, f) for f in FIELDS}}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "HarnessProfile":
        if not isinstance(raw, dict):
            raise ProfileError("profile 必须是对象")
        unknown = set(raw) - set(FIELDS) - {"profile_id"}
        if unknown:
            raise ProfileError("未知字段: " + ", ".join(sorted(unknown)))
        return cls(**raw)

    def fingerprint(self) -> str:
        """内容指纹（16 位 hex）。与 profile_id 无关：改名不改指纹。"""
        payload = {f: getattr(self, f) for f in FIELDS}
        return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()[:16]

    # ---------- 派生与比较 ----------
    def apply(self, patch: Optional[Dict[str, Any]], *, profile_id: Optional[str] = None,
              suffix: str = "cand") -> "HarnessProfile":
        """把字段级 patch 应用到一个**新对象**上；原对象（H₀）不变。

        ``patch`` 只允许 FIELDS 里的键；值整体替换，不做深合并——
        深合并会让「改了什么」在 diff 里看不出来。
        """
        patch = dict(patch or {})
        bad = set(patch) - set(FIELDS)
        if bad:
            raise ProfileError("patch 里有不可改字段: " + ", ".join(sorted(bad)))
        data = {f: getattr(self, f) for f in FIELDS}
        for key, value in patch.items():
            data[key] = value
        new_id = profile_id or f"{self.profile_id}+{suffix}"
        return HarnessProfile(profile_id=new_id, **{f: data[f] for f in FIELDS})

    def diff(self, other: "HarnessProfile") -> Dict[str, Dict[str, Any]]:
        """字段级差异；只列变化的字段，空 dict 表示内容一致。"""
        out: Dict[str, Dict[str, Any]] = {}
        for f in FIELDS:
            mine, theirs = getattr(self, f), getattr(other, f)
            if mine != theirs:
                out[f] = {"from": mine, "to": theirs}
        return out

    # ---------- 落盘 ----------
    @classmethod
    def load(cls, path: Union[str, Path]) -> "HarnessProfile":
        p = Path(path)
        if p.is_dir():
            p = p / PROFILE_FILE
        if not p.is_file():
            raise ProfileError(f"找不到 profile: {p}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProfileError(f"profile 不是合法 JSON: {p} ({exc})") from exc
        return cls.from_dict(raw)

    def save(self, path: Union[str, Path]) -> Path:
        p = Path(path)
        if p.is_dir() or p.suffix == "":
            p = p / PROFILE_FILE
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
        return p

    def snapshot(self, root: Union[str, Path], *, name: Optional[str] = None,
                 source: str = "") -> Path:
        """把当前 profile 固化成 ``root/<name>-<fingerprint>/``（含 manifest）。

        快照只增不改：同一 fingerprint 重复 snapshot 复用已有目录，不覆盖内容。
        """
        folder = f"{name or self.profile_id}-{self.fingerprint()}"
        dest = Path(root) / folder
        dest.mkdir(parents=True, exist_ok=True)
        profile_path = dest / PROFILE_FILE
        if not profile_path.is_file():
            self.save(profile_path)
        manifest_path = dest / MANIFEST_FILE
        if not manifest_path.is_file():
            manifest = {"profile_id": self.profile_id, "fingerprint": self.fingerprint(),
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                        "source": source}
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
        return dest

    @classmethod
    def from_snapshot(cls, path: Union[str, Path]) -> "HarnessProfile":
        """按快照目录读回，并核对内容指纹（防止手改过却仍被当同一版）。"""
        p = Path(path)
        prof = cls.load(p)
        manifest_path = (p if p.is_dir() else p.parent) / MANIFEST_FILE
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            expect = manifest.get("fingerprint")
            if expect and expect != prof.fingerprint():
                raise ProfileError(
                    f"快照内容与 manifest 不符（期望 {expect}，实际 {prof.fingerprint()}）")
        return prof