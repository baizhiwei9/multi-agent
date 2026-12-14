"""示例：一个 Agent 同时绑「shell 只读执行」和「技能受限拉取」两个角色。

启动::

    python -m multi_agent.cli agent --hub http://127.0.0.1:8787 --id tools-a \
        --role "shell:run,ssh" --role "skills:fetch" \
        --handlers examples.tool_agent:register

边界：
- `shell.run` 只读，参数里的路径也要落在 `MULTI_AGENT_SHELL_ROOTS` 内；
- `shell.ssh` 主机在 `MULTI_AGENT_SSH_HOSTS`、远端可读目录在
  `MULTI_AGENT_SSH_ROOTS`，两者都配了才真正连接；
- `skills.fetch` 只从 `MULTI_AGENT_SKILL_SOURCES` 拉，落 `_incoming/` 待审，
  **不自动挂载**。
"""

from __future__ import annotations

from multi_agent import skills_loader
from multi_agent.integrations import shell as shell_integration

ROLES = shell_integration.role_manifest() + skills_loader.role_manifest()


def register(runtime) -> None:
    shell_integration.register(runtime)
    skills_loader.register(runtime)
