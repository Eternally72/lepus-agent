from collections.abc import Iterable

from .base import Tool, ToolDefinition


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

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)
