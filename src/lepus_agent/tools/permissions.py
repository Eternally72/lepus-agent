from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .base import Permission, Tool, ToolCall
from .registry import ToolRegistry

if TYPE_CHECKING:
    from lepus_agent.memory.policy import MemoryPolicy
    from lepus_agent.skills import ReviewInstall


@dataclass(frozen=True)
class ToolPolicy:
    overrides: Mapping[str, Permission] = field(default_factory=dict)
    confirm: Callable[[ToolCall], Awaitable[bool]] | None = None
    review_install: ReviewInstall | None = None

    def permission_for(self, tool: Tool) -> Permission:
        name = tool.definition.name
        permission = Permission(self.overrides.get(name, tool.permission))
        if name == "skill_install" and permission == Permission.ALLOW:
            return Permission.ASK
        return permission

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
        return replace(self, overrides=overrides)

    def validate(self, registry: ToolRegistry) -> None:
        for name, mode in self.overrides.items():
            # Skill tools only appear on eligible turns.
            if registry.get(name) is None and name not in {
                "skill_view",
                "skill_install",
            }:
                raise ValueError(f"权限配置指定了未注册工具：{name}")
            if mode not in Permission:
                raise ValueError(f"工具 {name} 的权限配置无效")
