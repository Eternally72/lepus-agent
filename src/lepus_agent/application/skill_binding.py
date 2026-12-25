"""Prepare the prompt, skills and tool permissions as a single decision."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.events import RunEvents
from lepus_agent.skills.engine import (
    ActiveSkill,
    SkillChoices,
    activate,
    parse_invocation,
    suggest,
)
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.store import SkillRegistry
from lepus_agent.tools import Tool, ToolPolicy, ToolRegistry
from lepus_agent.tools.skills import requests_install, skill_install_tool


@dataclass(frozen=True)
class SkillBinding:
    prompt: str
    tools: tuple[Tool, ...]
    policy: ToolPolicy
    skill: ActiveSkill | SkillChoices | None = None


def bind_skills(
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
        else suggest(task, registry, tools, policy, events=events)
    )
    return SkillBinding(task, tools, policy, skill)
