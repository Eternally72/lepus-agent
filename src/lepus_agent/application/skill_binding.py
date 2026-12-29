"""Prepare the prompt, skills and tool permissions as a single decision."""

import logging
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from lepus_agent.core.context import ContextBudget
from lepus_agent.core.prompt import skill_instructions
from lepus_agent.events import RunEvents
from lepus_agent.learning.observation import teachable
from lepus_agent.learning.teaching import LessonMode, requested_outline
from lepus_agent.memory.privacy import session_collection
from lepus_agent.provider.base import TextMessage
from lepus_agent.skills.engine import (
    ActiveSkill,
    SkillChoices,
    activate,
    parse_invocation,
    suggest,
)
from lepus_agent.skills.lesson_review import quota_available
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.store import SkillRegistry
from lepus_agent.tools import Permission, Tool, ToolPolicy, ToolRegistry
from lepus_agent.tools.skills import (
    procedure_tool,
    requests_install,
    skill_install_tool,
)
from lepus_agent.tools.workflows.steps import READ_OPERATIONS
from lepus_agent.tools.workflows.tool import proposal_tool

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkillBinding:
    prompt: str
    tools: tuple[Tool, ...]
    policy: ToolPolicy
    skill: ActiveSkill | SkillChoices | None = None
    guidance: str = ""
    lesson_mode: LessonMode | None = None


def _demonstration(binding: SkillBinding) -> SkillBinding:
    """Prioritize real operations without changing which tools are authorized."""
    by_name = {t.definition.name: t for t in binding.tools}
    reads = [by_name[n] for n in READ_OPERATIONS if n in by_name]
    others = [t for t in binding.tools if t.definition.name not in READ_OPERATIONS]
    hint = (
        "\n\n技能建议由系统在答复后单独整理。不要用记忆工具保存流程，不能宣称已经发布。"
        "若用户只教步骤，勿执行。若用户还要求实际执行，直接调用所需工具，不要复述计划。"
        "得到真实结果或遇到具体阻碍后再答复。"
    )
    if all(
        name in by_name and binding.policy.can_request(by_name[name])
        for name in ("list_files", "read_file")
    ):
        hint += (
            "要求列文件时先调用 list_files，当前目录传 {}。读取目录中已经找到的文件时，"
            "直接调用 read_file，无需再搜索。path 照抄文件名，省略可选参数。"
        )
    return replace(
        binding, tools=(*reads, *others), guidance=hint, lesson_mode="deferred"
    )


def offer_learning(
    binding: SkillBinding,
    system: str,
    budget: ContextBudget,
    *,
    db: sqlite3.Connection,
    workspace: Path,
    session_id: str,
    workflows: bool,
    observation_calls: int,
) -> SkillBinding:
    prompt = binding.prompt

    def collecting() -> bool:
        return session_collection(db, workspace, session_id) == "on"

    if requests_install(prompt) or not collecting():
        return binding

    reserve = 512
    if isinstance(binding.skill, ActiveSkill):
        reserve += budget.size("\n\n" + skill_instructions(binding.skill))

    def fits(candidate: SkillBinding, extra: int = 0) -> bool:
        needed = budget.input_size(
            [
                TextMessage("system", system + candidate.guidance),
                TextMessage("user", prompt),
            ],
            [t.definition for t in candidate.tools],
        )
        return needed + extra + reserve <= budget.window - budget.output

    def add(tool: Tool | None, hint: str = "", extra: int = 0) -> bool:
        nonlocal binding, reserve
        if not tool or not binding.policy.can_request(tool):
            return False
        candidate = replace(
            binding, tools=(*binding.tools, tool), guidance=binding.guidance + hint
        )
        if fits(candidate, extra):
            binding = candidate
            reserve += extra
            return True
        return False

    policy = binding.policy
    # A named list with an explicit save request has a known boundary. When
    # demonstrations are enabled, leave the task slots to actual operations.
    if (
        workflows
        and observation_calls
        and requested_outline(prompt)
        and policy.overrides.get("learn_procedure", Permission.ALLOW)
        == Permission.ALLOW
    ):
        deferred = _demonstration(binding)
        try:
            if fits(deferred) and quota_available(
                db, str(workspace.resolve()), session_id, observation_calls
            ):
                return deferred
        except sqlite3.OperationalError:
            logger.warning("教学额度暂不可用，本轮不安排额外请求")
            return binding
    if teachable(prompt):
        hint = (
            "\n\n用户在本轮亲自教了长期步骤并希望形成技能时，调用一次 learn_procedure。"
            "按原文顺序摘取场景和步骤，不从历史、文件或单次请求推测。"
            "若还要求执行，先完成任务，已有成功结果就直接使用。"
        )
        if workflows:
            # A saved suggestion disappears on resume. Keep system guidance
            # stable and let the available tools identify current suggestions.
            hint += (
                "本轮已示范步骤时，在 demonstrated_by 依次填入实际成功的文件工具名。"
                "把过去的操作保存为工作流只能用 workflow_propose，工具缺席说明暂无可用建议。"
            )
        hint += "按回执说明进度，未成功不得声称已保存。"
        if add(procedure_tool(prompt, workflows=workflows), hint, budget.size(prompt)):
            binding = replace(binding, lesson_mode="inline")
    if workflows:
        try:
            add(
                proposal_tool(
                    db, workspace, prompt, binding.tools, policy, collecting=collecting
                )
            )
        except sqlite3.OperationalError:
            logger.warning("工作流索引暂不可用，跳过本轮操作建议")
    return binding


async def bind_skills(
    prompt: str,
    tools: tuple[Tool, ...],
    policy: ToolPolicy,
    *,
    skills: SkillPolicy,
    db: sqlite3.Connection,
    home: Path,
    workspace: Path,
    events: RunEvents,
) -> SkillBinding:
    """Keep source review permissions on the installer, never on a follow-up tool."""
    ref, task = parse_invocation(prompt, skills)
    install = not ref and skills.activation != "off" and requests_install(task)
    if not (ref or install or skills.activation == "auto"):
        return SkillBinding(task, tools, policy)

    registry = SkillRegistry(db, home, workspace)
    if install:
        policy.validate(ToolRegistry(tools))
        installer = skill_install_tool(registry, policy, events.turn_id)
        allowed = policy.can_request(installer) and policy.review_install
        return SkillBinding(
            task, (installer,) if allowed else (), ToolPolicy(confirm=policy.confirm)
        )

    skill = (
        activate(ref, registry, tools, policy, events=events)
        if ref
        else await suggest(task, registry, tools, policy, events=events, semantic=True)
    )
    return SkillBinding(task, tools, policy, skill)
