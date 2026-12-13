"""Select a single approved skill from the current user message."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from lepus_agent.tools import Tool, ToolPolicy

from .frontmatter import SkillFormatError, validate_name
from .policy import SkillPolicy, check_requirements
from .store import SkillRegistry
from .versions import SkillVersion


@dataclass(frozen=True)
class ActiveSkill:
    ref: str
    snapshot: SkillVersion = field(repr=False)
    registry: SkillRegistry = field(repr=False)
    reason: str = "explicit"

    def check_active(self) -> None:
        """Check the current grant without reloading or replacing the pinned body."""
        item = self.registry.get(self.snapshot.skill_id)
        if not item.enabled or item.status != "ready":
            raise ValueError(f"技能 {self.ref} 已停用或不可用，本轮已停止")


def parse_invocation(prompt: str, policy: SkillPolicy) -> tuple[str | None, str]:
    """Separate the leading selector from the task before memory lookup and replay."""
    if policy.activation == "off" or not prompt.lstrip().startswith("$"):
        return None, prompt
    token, *task = prompt.split(maxsplit=1)
    ref = token[1:]
    # Keep currency, shell variables and inline math in ordinary questions.
    if not ref.startswith(("project/", "global/")):
        if ref.isdecimal():
            return None, prompt
        try:
            validate_name(ref)
        except SkillFormatError:
            return None, prompt
    if not task:
        raise ValueError("请在技能名称后用空格分隔并写明本轮任务")
    return ref, task[0]


def activate(
    ref: str, registry: SkillRegistry, tools: Sequence[Tool], tool_policy: ToolPolicy
) -> ActiveSkill:
    item = registry.get(ref)
    snapshot = registry.resolve(item.id)
    check_requirements(snapshot.document, tools, tool_policy)
    return ActiveSkill(item.ref, snapshot, registry)
