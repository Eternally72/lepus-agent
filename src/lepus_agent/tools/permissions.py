from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .base import Permission, Tool, ToolCall
from .registry import ToolRegistry

if TYPE_CHECKING:
    from lepus_agent.memory.policy import MemoryPolicy
    from lepus_agent.skills import ReviewInstall


_GROUPS = {
    "workspace": ("list_files", "search_files", "search_text", "current_time"),
    "git": ("git_status", "git_diff"),
    "web": ("web_fetch", "web_search"),
    "desktop": ("open_app", "open_url"),
    "browser": ("browser_open", "browser_back"),
    "plugins": ("plugin_call",),
    "agents": ("delegate_task",),
    "workflows": ("workflow_run",),
    "schedule": ("schedule_followup",),
    "sandbox": ("sandbox_run",),
}
_OPTIONAL = frozenset(name for names in _GROUPS.values() for name in names)


def tool_grants(
    groups: str | None,
    overrides: Mapping[str, Permission] | None = None,
    *,
    search_url: str | None = None,
    workspace: Path | None = None,
) -> dict[str, Permission]:
    """Resolve a terminal selection before applying explicit grants and denials."""
    groups = "auto" if groups is None else groups.strip()
    if groups == "auto":
        from .desktop import available as desktop_available
        from .git import git_available
        from .sandbox.backend import installed as sandbox_installed

        groups = (
            "workspace,git,web,agents,workflows"
            if git_available(workspace or Path.cwd())
            else "workspace,web,agents,workflows"
        )
        groups += ",schedule"
        if desktop_available():
            groups += ",desktop"
        if sandbox_installed():
            groups += ",sandbox,browser,plugins"
    grants = {}
    if groups not in {"", "none"}:
        for value in groups.split(","):
            group = value.strip()
            if group not in _GROUPS:
                raise ValueError("请用 auto、none 或逗号分隔的 " + "、".join(_GROUPS))
            mode = (
                Permission.ASK
                if group
                in {
                    "web",
                    "desktop",
                    "sandbox",
                    "plugins",
                    "agents",
                    "workflows",
                    "schedule",
                }
                else Permission.ALLOW
            )
            grants.update(dict.fromkeys(_GROUPS[group], mode))
            if group == "browser":
                grants["browser_open"] = Permission.ASK
    grants.update(overrides or {})
    if not search_url or not search_url.strip():
        grants.pop("web_search", None)
    return grants


@dataclass(frozen=True)
class ToolPolicy:
    overrides: Mapping[str, Permission] = field(default_factory=dict)
    confirm: Callable[[ToolCall], Awaitable[bool]] | None = None
    review_install: ReviewInstall | None = None
    search_url: str | None = field(default=None, repr=False)

    def optional_permission(self, name: str) -> Permission | None:
        """Distinguish a disabled optional tool from an unknown tool."""
        if (
            name in {"memory", "memory_write"}
            and self.overrides.get(name) == Permission.DENY
        ):
            return Permission.DENY
        if name not in _OPTIONAL:
            return None
        # Browser history belongs to this turn. Without approval for opening
        # the first page there is no history to navigate.
        if name in {"schedule_followup", "browser_back"} and self.confirm is None:
            return Permission.DENY
        if name == "web_search" and not (self.search_url or "").strip():
            return Permission.DENY
        return self._effective(name, Permission.DENY)

    def permission_for(self, tool: Tool) -> Permission:
        return self._effective(tool.definition.name, tool.permission)

    def _effective(self, name: str, default: Permission) -> Permission:
        permission = Permission(self.overrides.get(name, default))
        if name == "web_search" and permission == Permission.ALLOW:
            from .search import AUTO_SEARCH, DEFAULT_SEARCH_URL

            if self.search_url in {AUTO_SEARCH, DEFAULT_SEARCH_URL}:
                return Permission.ASK
        if name in _GROUPS["browser"] and (
            self.overrides.get("web_fetch") == Permission.DENY
            or self.overrides.get("browser_open", Permission.DENY) == Permission.DENY
        ):
            return Permission.DENY
        if (
            name in {"search_text", "git_diff", "sandbox_run"}
            and permission != Permission.DENY
        ):
            read = Permission(self.overrides.get("read_file", Permission.ALLOW))
            if read != Permission.ALLOW:
                return read
        if (
            name
            in {
                "skill_install",
                "sandbox_run",
                "browser_open",
                "open_app",
                "open_url",
                "plugin_call",
                "delegate_task",
                "workflow_run",
                "workflow_propose",
                "schedule_followup",
            }
            and permission == Permission.ALLOW
        ):
            return Permission.ASK
        return permission

    def can_request(self, tool: Tool) -> bool:
        permission = self.permission_for(tool)
        return permission == Permission.ALLOW or (
            permission == Permission.ASK and self.confirm is not None
        )

    def for_memory(self, policy: MemoryPolicy) -> ToolPolicy:
        overrides = dict(self.overrides)
        if policy.collects_sessions:
            # A standing grant for explicit writes must not bypass review.
            overrides["memory_write"] = (
                Permission.ASK if policy.can_extract(overrides) else Permission.DENY
            )
            if policy.write == "auto":
                overrides["memory"] = overrides["memory_write"]
            else:
                overrides.pop("memory", None)
        elif policy.write != "explicit":
            # Unavailable tools remain unknown, unless the host explicitly
            # refused the operation and needs a denial receipt.
            for name in ("memory", "memory_write"):
                if overrides.get(name) != Permission.DENY:
                    overrides.pop(name, None)
        elif overrides.get("memory") == Permission.DENY:
            overrides.setdefault("memory_write", Permission.DENY)
        if policy.summaries and overrides.get("memory_write") != Permission.DENY:
            overrides.pop("memory_write", None)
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
            if mode not in Permission:
                raise ValueError(f"工具 {name} 的权限配置无效")
            if self.optional_permission(name) == Permission.DENY:
                continue
            # Skill tools only appear on eligible turns.
            if registry.get(name) is None and name not in {
                "open_app",
                "open_url",
                "skill_view",
                "learn_procedure",
                "skill_install",
                "plugin_call",
                "delegate_task",
                "workflow_run",
                "workflow_propose",
            }:
                raise ValueError(f"权限配置指定了未注册工具：{name}")
