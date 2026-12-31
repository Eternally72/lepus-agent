from collections.abc import Callable
from pathlib import Path
from time import time
from typing import TYPE_CHECKING

from .base import Permission, Tool
from .echo import ECHO
from .permissions import ToolPolicy

if TYPE_CHECKING:
    from lepus_agent.memory.engine import MemoryEngine
    from lepus_agent.memory.notes import MemoryStore

    from .search import HostedSearch

BUILTIN_TOOLS = (ECHO,)


def everyday_tools(
    search_url: str | None, *, hosted: HostedSearch | None = None
) -> tuple[Tool, ...]:
    """Bind the same services for direct terminal commands and model requests."""
    from .desktop import desktop_tools
    from .web import web_tools

    return (*web_tools(search_url, hosted=hosted), *desktop_tools())


def build_tools(
    *,
    memory: MemoryStore,
    workspace: Path,
    home: Path,
    engine: MemoryEngine | None = None,
    policy: ToolPolicy | None = None,
    hosted_search: HostedSearch | None = None,
    tool_event_id: Callable[[], int] | None = None,
    now: Callable[[], float] = time,
) -> tuple[Tool, ...]:
    """Bind tools to the same profile and workspace as the prompt."""
    from .memory import memory_tool, summary_tools
    from .read_file import read_file_tool

    if policy and policy.data_only:
        return ()
    if policy and policy.file_scope:
        return (policy.file_scope.reader(),)
    reader = read_file_tool(workspace, home)
    tools = [*BUILTIN_TOOLS, reader]
    if (
        engine is None
        or engine.policy.write == "explicit"
        or (engine.policy.write == "auto" and engine.policy.collects_sessions)
    ):
        tools.append(memory_tool(memory, engine))
    if engine is not None:
        tools.extend(summary_tools(engine))
    if policy and policy.overrides:
        from .browser import browser_tools
        from .clock import clock_tool
        from .files import file_tools
        from .git import git_tools
        from .sandbox.tool import sandbox_tool

        root, profile = workspace.resolve(), home.resolve()
        if policy.optional_permission("plugin_call") == Permission.ASK:
            from .plugins.tool import plugin_tools

            tools.extend(plugin_tools(profile, root))
        extras = (
            *file_tools(
                root,
                profile,
                suggest_listing=policy.optional_permission("list_files")
                == Permission.ALLOW,
                suggest_read=policy.permission_for(reader) == Permission.ALLOW,
            ),
            clock_tool(
                now,
                include_date=hosted_search is not None
                and policy.optional_permission("current_time") == Permission.ALLOW,
            ),
            *git_tools(root, profile),
            *everyday_tools(policy.search_url, hosted=hosted_search),
            *browser_tools(),
            sandbox_tool(root, profile, tool_event_id),
        )
        tools.extend(
            t
            for t in extras
            if policy.optional_permission(t.definition.name)
            in (Permission.ALLOW, Permission.ASK)
        )
        if policy.optional_permission("workflow_run") == Permission.ASK:
            from .workflows.tool import workflow_tools

            tools.extend(workflow_tools(profile, root, tools, policy))
    return tuple(tools)
