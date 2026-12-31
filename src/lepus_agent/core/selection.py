"""One offer per turn. No skill registry is imported during a normal model call."""

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from lepus_agent.events import RunEvents
from lepus_agent.provider.base import Message
from lepus_agent.tools import Tool, ToolCall, ToolPolicy

from .context import TurnContext

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from lepus_agent.skills.engine import ActiveSkill, SkillChoices


class SkillSelection:
    def __init__(self, events: RunEvents):
        self.events = events
        self.active: ActiveSkill | None = None
        self._choices: SkillChoices | None = None
        self._loaded = False
        self.selector: Tool | None = None

    def offer(
        self,
        skill: ActiveSkill | SkillChoices | None,
        context: TurnContext,
        messages: Sequence[Message],
        policy: ToolPolicy | None,
        max_steps: int,
    ) -> None:
        if skill is None:
            return
        from lepus_agent.skills.engine import ActiveSkill

        if isinstance(skill, ActiveSkill):
            skill.emit(self.events, "skill.selected", 1)
            if skill.reason == "explicit" or context.fits_skill(skill, messages):
                self.active = skill
            else:
                logger.info("上下文预算不足，跳过自动匹配的技能")
                skill.emit(self.events, "skill.skipped", 1, detail="budget")
            return

        from lepus_agent.tools.skills import skill_view_tool

        selector = skill_view_tool(skill, context, messages) if max_steps >= 3 else None
        if not selector:
            skill.skipped(self.events, "step_limit" if max_steps < 3 else "budget")
        elif policy and not policy.can_request(selector):
            skill.skipped(self.events, "permission_denied")
        else:
            self._choices = skill
            self.selector = selector

    def observe(self, calls: Sequence[ToolCall]) -> None:
        if (
            self.selector
            and self._choices
            and not any(call.name == self.selector.definition.name for call in calls)
        ):
            self._choices.skipped(self.events, "not_selected")
            self._choices = None

    def resolve(self, step: int) -> None:
        """Expire the first-step selector after execution, even if ignored."""
        self.selector = None
        if choices := self._choices:
            self.active = choices.selected
            if self.active:
                self.active.emit(self.events, "skill.selected", step)
            else:
                choices.skipped(self.events)
        self._choices = None

    def prepared(self, step: int, *, fits: bool) -> None:
        if self.active and not self._loaded:
            if fits:
                self.active.load(self.events, step)
                self._loaded = True
            else:
                self.active.emit(self.events, "skill.skipped", step, detail="budget")

    def check(self) -> None:
        if self.active:
            self.active.check_active()
