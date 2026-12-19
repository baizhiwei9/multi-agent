"""Harness 基类：只保留 profile（外壳配置的版本化底座）。

演进循环（probe / compose / experience / evolve）已迁至 ``ak_harness.evolution``。
本包不再导出这些符号，避免两处实现漂移。
"""
from __future__ import annotations

from .profile import FIELDS, HarnessProfile, ProfileError

__all__ = ["HarnessProfile", "ProfileError", "FIELDS"]
