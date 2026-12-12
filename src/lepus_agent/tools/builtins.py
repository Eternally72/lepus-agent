from pathlib import Path
from typing import TYPE_CHECKING

from .base import Tool
from .echo import ECHO
from .memory import memory_tool
from .read_file import read_file_tool

if TYPE_CHECKING:
    from lepus_agent.memory.notes import MemoryStore

BUILTIN_TOOLS = (ECHO,)


def build_tools(
    *, memory: MemoryStore, workspace: Path, home: Path
) -> tuple[Tool, ...]:
    """Bind tools to the same profile and workspace as the prompt."""
    return (*BUILTIN_TOOLS, memory_tool(memory), read_file_tool(workspace, home))
