from pathlib import Path
from typing import TYPE_CHECKING

from .base import Tool
from .echo import ECHO
from .read_file import read_file_tool

if TYPE_CHECKING:
    from lepus_agent.memory.engine import MemoryEngine
    from lepus_agent.memory.notes import MemoryStore

BUILTIN_TOOLS = (ECHO,)


def build_tools(
    *,
    memory: MemoryStore,
    workspace: Path,
    home: Path,
    engine: MemoryEngine | None = None,
) -> tuple[Tool, ...]:
    """Bind tools to the same profile and workspace as the prompt."""
    from .memory import atomic_tools, memory_tool

    tools = [*BUILTIN_TOOLS, read_file_tool(workspace, home)]
    if engine is None or engine.policy.write == "explicit":
        tools.append(memory_tool(memory))
    if engine is not None:
        tools.extend(atomic_tools(engine))
    return tuple(tools)
