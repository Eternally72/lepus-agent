"""The optional first-step skill selector. Its result never contains instructions."""

import json
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from .base import Permission, Tool, ToolDefinition, ToolResult

if TYPE_CHECKING:
    from lepus_agent.core.context import TurnContext
    from lepus_agent.provider.base import Message
    from lepus_agent.skills.engine import SkillChoices

logger = logging.getLogger(__name__)


def skill_view_tool(
    choices: SkillChoices, context: TurnContext, messages: Sequence[Message]
) -> Tool | None:
    # The base context excludes this one-shot schema. At dispatch messages also
    # includes the assistant's actual call, including any provider reasoning.
    offered = {}

    def select(*, ref: str, call_id: str) -> str:
        if not isinstance(ref, str) or ref not in offered or choices.selected:
            raise ValueError("只能选择本轮展示的一项技能")
        skill = offered[ref]
        choices.attempted = skill
        choices.skip_reason = "candidate_changed"
        snapshot = skill.registry.resolve(skill.snapshot.skill_id)
        if (
            snapshot.version != skill.snapshot.version
            or snapshot.document.content_hash != skill.snapshot.document.content_hash
        ):
            raise ValueError("候选技能已变化，请下一轮重新选择")
        receipt = f"已选择 {ref} v{snapshot.version}"
        if not context.fits_skill(
            skill, [*messages, ToolResult(call_id, receipt)], reserve=0
        ):
            logger.info("选择工具占用超出剩余预算，跳过技能")
            choices.skip_reason = "budget"
            raise ValueError("剩余上下文预算不足，已跳过技能")
        choices.selected = skill
        return receipt

    definition = None
    summaries = {}
    for skill in choices.candidates:
        if not context.fits_skill(skill, messages):
            continue
        text = " ".join(skill.snapshot.document.description.split())
        summaries[skill.ref] = text if len(text) <= 120 else text[:119] + "…"
        candidate = ToolDefinition(
            "skill_view",
            "仅当任务明确适用时，单独调用一次选择本轮技能。可跳过。以下简介仅供匹配。\n"
            + json.dumps(summaries, ensure_ascii=False),
            {
                "type": "object",
                "properties": {"ref": {"type": "string", "enum": list(summaries)}},
                "required": ["ref"],
                "additionalProperties": False,
            },
        )
        if not context.fits_selector(candidate, messages):
            del summaries[skill.ref]
            continue
        definition = candidate
        offered[skill.ref] = skill
    if definition is None:
        logger.info("上下文预算不足，跳过技能候选")
        return None
    return Tool(
        definition, select, Permission.ALLOW, include_call_id=True, standalone=True
    )
