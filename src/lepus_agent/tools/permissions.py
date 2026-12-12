from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from .base import Permission, ToolCall
from .registry import ToolRegistry


@dataclass(frozen=True)
class ToolPolicy:
    overrides: Mapping[str, Permission] = field(default_factory=dict)
    confirm: Callable[[ToolCall], Awaitable[bool]] | None = None

    def validate(self, registry: ToolRegistry) -> None:
        for name, mode in self.overrides.items():
            if registry.get(name) is None:
                raise ValueError(f"权限配置指定了未注册工具：{name}")
            if mode not in Permission:
                raise ValueError(f"工具 {name} 的权限配置无效")
