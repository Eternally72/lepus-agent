from collections.abc import Iterable
from typing import TYPE_CHECKING

from .base import Tool, ToolDefinition

if TYPE_CHECKING:
    from .permissions import ToolPolicy


class ToolRegistry:
    """The tools available to one run, indexed by their advertised names."""

    def __init__(self, tools: Iterable[Tool]):
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            name = tool.definition.name
            if name in self._tools:
                raise ValueError(f"工具重复注册：{name}")
            self._tools[name] = tool

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(tool.definition for tool in self._tools.values())

    def visible(self, policy: ToolPolicy | None) -> tuple[ToolDefinition, ...]:
        """Keep unavailable tools registered for receipts but out of prompts."""
        if policy is None:
            return self.definitions
        return tuple(
            tool.definition for tool in self._tools.values() if policy.can_request(tool)
        )

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)
