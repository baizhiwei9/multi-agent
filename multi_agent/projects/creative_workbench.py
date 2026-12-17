"""Creative Workbench project: DSH role subagents coordinated through the Hub.

每个角色是一个 capability/action。真正的角色执行由 DSH 的 role worker 承担：
worker 从 Hub 领取 task，按角色启动一个 DSH subagent，回结果/notify。
本文件只声明角色与 pipeline；通信、任务、调用图、token/费用由框架统一处理。
"""
from __future__ import annotations

from typing import Any, Dict

from .base import Project, RoleSpec

CREATIVE_PLAN_PIPELINE: Dict[str, Any] = {
    "name": "creative_workbench_plan",
    "project": "creative-workbench",
    "description": "创作工作台规划：设定/人物 → 卷章大纲 → 场景调度/情节表 → 需求忠实度审校",
    "render_map": True,
    "render_runtime": True,
    "render_flow": True,
    "steps": [
        {
            "name": "assets", "capability": "creative-asset-keeper", "action": "run",
            "params": {"project": "${params.project}", "mode": "${params.mode}"},
            "timeout_s": 1800,
        },
        {
            "name": "outline", "capability": "creative-outline", "action": "run",
            "params": {"project": "${params.project}", "mode": "${params.mode}"},
            "depends_on": ["assets"], "timeout_s": 1800,
        },
        {
            "name": "scenes", "capability": "creative-scene-scheduler", "action": "run",
            "params": {"project": "${params.project}", "mode": "${params.mode}"},
            "depends_on": ["outline"], "timeout_s": 1800,
        },
        {
            "name": "plan_review", "capability": "creative-continuity", "action": "run",
            "params": {"project": "${params.project}", "mode": "${params.mode}", "phase": "plan"},
            "depends_on": ["scenes"], "timeout_s": 1800,
        },
    ],
}

CREATIVE_AUTHOR_PIPELINE: Dict[str, Any] = {
    "name": "creative_workbench_author",
    "project": "creative-workbench",
    "description": "创作工作台作者产出：逐场正文 → 连贯审校",
    "render_map": True,
    "render_runtime": True,
    "render_flow": True,
    "steps": [
        {
            "name": "author", "capability": "creative-author", "action": "run",
            "foreach": {"from": "${params.scenes}", "as": "scene", "max": 80},
            "params": {"project": "${params.project}", "mode": "author", "scene_id": "${scene}"},
            "timeout_s": 3600,
        },
        {
            "name": "continuity", "capability": "creative-continuity", "action": "run",
            "params": {"project": "${params.project}", "mode": "author", "phase": "prose"},
            "depends_on": ["author"], "timeout_s": 3600,
        },
    ],
}

CREATIVE_DIRECTOR_PLAN_PIPELINE: Dict[str, Any] = {
    "name": "creative_workbench_director_plan",
    "project": "creative-workbench",
    "description": "导演规划：导演素材 → 分镜 → 连贯审校（用户确认前）",
    "render_map": True,
    "render_runtime": True,
    "render_flow": True,
    "steps": [
        {
            "name": "director_assets", "capability": "director-asset-keeper", "action": "run",
            "params": {"project": "${params.project}/director", "creative_project": "${params.project}", "mode": "director"},
            "timeout_s": 3600,
        },
        {
            "name": "shots", "capability": "director-screenwriter", "action": "run",
            "params": {"project": "${params.project}/director", "creative_project": "${params.project}", "mode": "director"},
            "depends_on": ["director_assets"], "timeout_s": 3600,
        },
        {
            "name": "continuity", "capability": "creative-continuity", "action": "run",
            "params": {"project": "${params.project}", "director_project": "${params.project}/director", "phase": "story"},
            "depends_on": ["shots"], "timeout_s": 3600,
        },
    ],
}

CREATIVE_DIRECTOR_WORK_PIPELINE: Dict[str, Any] = {
    "name": "creative_workbench_director_work",
    "project": "creative-workbench",
    "description": "导演产出：视觉生成 → 剪辑成片 → 审片（用户确认后）",
    "render_map": True,
    "render_runtime": True,
    "render_flow": True,
    "steps": [
        {
            "name": "visual", "capability": "director-visual", "action": "run",
            "params": {"project": "${params.project}/director", "creative_project": "${params.project}", "mode": "director", "shot_ids": "${params.shots}"},
            "timeout_s": 3600,
        },
        {
            "name": "editor", "capability": "director-editor", "action": "run",
            "params": {"project": "${params.project}/director", "creative_project": "${params.project}", "mode": "director"},
            "depends_on": ["visual"], "timeout_s": 3600,
        },
        {
            "name": "review", "capability": "director-reviewer", "action": "run",
            "params": {"project": "${params.project}/director", "creative_project": "${params.project}", "mode": "director"},
            "depends_on": ["editor"], "timeout_s": 3600,
        },
    ],
}


class CreativeWorkbenchProject(Project):
    name = "creative-workbench"
    title = "创作工作台"
    description = "作者/导演双工作台：DSH 角色 subagent 作为 Hub worker 执行 roles/pipeline"
    audit_project = None
    roles = [
        RoleSpec("creative-asset-keeper", ["run"], "公共素材管理：设定/人物/地点/物件/关系"),
        RoleSpec("creative-outline", ["run"], "卷章大纲"),
        RoleSpec("creative-scene-scheduler", ["run"], "场景调度/情节表"),
        RoleSpec("creative-author", ["run"], "作者正文"),
        RoleSpec("creative-continuity", ["run"], "连贯与需求忠实度审校（brief_fidelity）"),
        RoleSpec("director-asset-keeper", ["run"], "导演素材/定妆"),
        RoleSpec("director-screenwriter", ["run"], "分镜表"),
        RoleSpec("director-visual", ["run"], "视觉生成"),
        RoleSpec("director-editor", ["run"], "剪辑/成片"),
        RoleSpec("director-reviewer", ["run"], "导演审片"),
    ]
    pipeline = CREATIVE_PLAN_PIPELINE
    extra_pipelines = (CREATIVE_AUTHOR_PIPELINE, CREATIVE_DIRECTOR_PLAN_PIPELINE, CREATIVE_DIRECTOR_WORK_PIPELINE)
    default_params = {"mode": "author",
                      # 开关必须显式声明（spec/switches.json）：角色链路长、每席都要跑工具
                      "wrap_up": {"enabled": False},
                      "plan_graph": {"enabled": False}}
    def handlers(self):
        return {}
