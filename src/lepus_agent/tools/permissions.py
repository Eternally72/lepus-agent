from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from lepus_agent.memory.policy import MemoryPolicy

from .base import Permission, Tool, ToolCall
from .registry import ToolRegistry


@dataclass(frozen=True)
class ToolPolicy:
    overrides: Mapping[str, Permission] = field(default_factory=dict)
    confirm: Callable[[ToolCall], Awaitable[bool]] | None = None

    def permission_for(self, tool: Tool) -> Permission:
        return Permission(self.overrides.get(tool.definition.name, tool.permission))

    def can_request(self, tool: Tool) -> bool:
        permission = self.permission_for(tool)
        return permission == Permission.ALLOW or (
            permission == Permission.ASK and self.confirm is not None
        )

    def for_memory(self, policy: MemoryPolicy) -> ToolPolicy:
        overrides = dict(self.overrides)
        if policy.write != "explicit":
            overrides.pop("memory", None)
            overrides.pop("memory_write", None)
        elif overrides.get("memory") == Permission.DENY:
            overrides.setdefault("memory_write", Permission.DENY)
        if policy.read == "off":
            overrides.pop("memory_search", None)
        elif (
            policy.read == "manual"
            and overrides.get("memory_search") == Permission.ALLOW
        ):
            overrides["memory_search"] = Permission.ASK
        return ToolPolicy(overrides, self.confirm)

    def validate(self, registry: ToolRegistry) -> None:
        for name, mode in self.overrides.items():
            # The first-step selector is absent on turns without candidates.
            if registry.get(name) is None and name != "skill_view":
                raise ValueError(f"权限配置指定了未注册工具：{name}")
            if mode not in Permission:
                raise ValueError(f"工具 {name} 的权限配置无效")
