"""Host-side skill activation and tool availability checks."""

from collections.abc import Sequence
from dataclasses import dataclass

from lepus_agent.tools import Tool, ToolPolicy

from .models import SkillDocument


@dataclass(frozen=True)
class SkillPolicy:
    activation: str = "explicit"
    learning: str = "explicit"

    def __post_init__(self) -> None:
        if self.learning not in ("off", "explicit"):
            raise ValueError("LEPUS_SKILL_LEARNING 应为 off 或 explicit")
        if self.activation not in ("off", "explicit", "auto"):
            raise ValueError("LEPUS_SKILL_ACTIVATION 应为 off、explicit 或 auto")

    def require_learning(self) -> None:
        if self.learning == "off" or self.activation == "off":
            raise ValueError("本次已关闭技能学习")


DEFAULT_SKILL_POLICY = SkillPolicy()


def required_tools(document: SkillDocument) -> tuple[str, ...]:
    metadata = document.frontmatter.get("metadata", {}).get("lepus", {})
    if not isinstance(metadata, dict) or "required-tools" not in metadata:
        return ()
    required = metadata["required-tools"]
    if not isinstance(required, list) or not all(
        isinstance(name, str) and name.strip() for name in required
    ):
        raise ValueError("metadata.lepus.required-tools 须为工具名称列表")
    return tuple(required)


def check_requirements(
    document: SkillDocument, tools: Sequence[Tool], policy: ToolPolicy
) -> None:
    """An optional Lepus declaration can rule out a skill, never grant access."""
    required = required_tools(document)
    by_name = {tool.definition.name: tool for tool in tools}
    for name in required:
        tool = by_name.get(name)
        if tool is None:
            raise ValueError(f"技能需要的工具未注册：{name}")
        if not policy.can_request(tool):
            raise ValueError(f"当前权限不允许使用技能所需的工具：{name}")
