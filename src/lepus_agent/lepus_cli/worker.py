"""Private child entry point. Started explicitly from /runtime start only."""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from time import time

from lepus_agent.application.service import serve
from lepus_agent.cli import scheduled_turns
from lepus_agent.commands import desktop_notifications
from lepus_agent.commands.runtime import LAUNCH
from lepus_agent.config import Settings, profile_home
from lepus_agent.terminal import tool_overrides
from lepus_agent.tools import Permission, ToolPolicy


def intersect(
    granted: dict[str, str], current: dict[str, Permission]
) -> dict[str, Permission]:
    """Reload restrictions without expanding what was granted at launch."""
    defaults = {"echo", "read_file", "memory_search", "skill_view"}
    result = {}
    for name in granted.keys() | current.keys():
        default = Permission.ALLOW if name in defaults else Permission.DENY
        result[name] = min(
            Permission(granted.get(name, default)),
            current.get(name, default),
            key=(Permission.DENY, Permission.ASK, Permission.ALLOW).index,
        )
    return result


async def main() -> None:
    launch = json.loads(os.environ.pop(LAUNCH))
    project = Path.cwd()

    def grants() -> dict[str, Permission]:
        root = project.stat()
        if [root.st_dev, root.st_ino] != launch["root"]:
            raise ValueError("项目目录已变化")
        return intersect(launch["tools"], tool_overrides())

    home = profile_home()
    if str(home) != launch["home"] or time() > launch["expires"]:
        raise ValueError("启动时资料目录已变化或启动请求过期")

    def configured() -> Settings:
        settings = Settings.load(terminal=True)
        if settings.home != home or Path.cwd() != project:
            raise ValueError("项目或资料目录已变化")
        read = min(
            launch["memory"], settings.memory.read, key=("off", "manual", "auto").index
        )
        skills = min(
            launch["skills"],
            settings.skills.activation,
            key=("off", "explicit", "auto").index,
        )
        return replace(
            settings,
            memory=replace(settings.memory, read=read),
            skills=replace(settings.skills, activation=skills),
        )

    async def dispatch(instance: str) -> None:
        if profile_home() != home or Path.cwd() != project:
            raise ValueError("项目或资料目录已变化")
        await scheduled_turns(
            configured,
            home=home,
            workspace=project,
            policy=ToolPolicy(grants()),
            detect_loops=launch["detect_loops"],
            runtime_id=instance,
        )

    await serve(
        home,
        project,
        dispatch,
        instance=launch["instance"],
        notify=desktop_notifications.send,
    )


if __name__ == "__main__":
    asyncio.run(main())
