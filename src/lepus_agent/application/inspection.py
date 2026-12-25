"""Inspect skills under the effective local tool and memory policy."""

from pathlib import Path

from lepus_agent.config import environment
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.skills.audit import recording
from lepus_agent.skills.checks import MAX_ITEMS, inspect_page
from lepus_agent.skills.store import SkillRegistry
from lepus_agent.tools import Permission, ToolPolicy, build_tools
from lepus_agent.tools.permissions import tool_grants
from lepus_agent.tools.search import terminal_search_url


def _available_tools(
    registry: SkillRegistry,
    overrides: dict[str, Permission] | None = None,
    memory_options: dict[str, str] | None = None,
) -> set[str]:
    values = environment()
    policy = MemoryPolicy.from_values(values | (memory_options or {}))
    search_url = terminal_search_url(values)
    workspace = Path(registry.workspace)
    if overrides is None:
        overrides = tool_grants(
            values.get("LEPUS_TOOLS"), workspace=workspace, search_url=search_url
        )
    memory = MemoryEngine(registry.db, registry.home, workspace, "__check__", policy)
    permissions = ToolPolicy(overrides, search_url=search_url).for_memory(policy)
    tools = build_tools(
        memory=memory.notes,
        workspace=workspace,
        home=registry.home,
        engine=memory,
        policy=permissions,
    )
    return {
        t.definition.name
        for t in tools
        if permissions.permission_for(t) != Permission.DENY
    }


def inspect_skills(
    registry: SkillRegistry,
    *,
    overrides: dict[str, Permission] | None = None,
    memory_options: dict[str, str] | None = None,
    limit: int = MAX_ITEMS,
    after: int = 0,
    idle: bool = False,
) -> str:
    with recording(registry, "check", "idle" if idle else "manual") as run:
        tools = _available_tools(registry, overrides, memory_options)
        return inspect_page(run, tools, limit, after)
