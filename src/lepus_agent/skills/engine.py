"""Select a single approved skill from the current user message."""

import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field

from lepus_agent.events import NO_EVENTS, RunEvents
from lepus_agent.memory.lexical import normalize
from lepus_agent.tools import Tool, ToolPolicy

from .frontmatter import SkillFormatError, validate_name
from .policy import SkillPolicy, check_requirements
from .retrieval import VISIBLE_LIMIT, search_skills
from .store import SkillRegistry
from .versions import SkillVersion

logger = logging.getLogger(__name__)


class SkillRevoked(ValueError):
    """An already selected skill was disabled or withdrawn."""


@dataclass(frozen=True)
class ActiveSkill:
    ref: str
    snapshot: SkillVersion = field(repr=False)
    registry: SkillRegistry = field(repr=False)
    reason: str = "explicit"
    revocations: int = 0

    def emit(
        self, events: RunEvents, kind: str, step: int, *, detail: str | None = None
    ) -> None:
        trigger = self.reason if self.reason in ("explicit", "skill_view") else "auto"
        events.emit(
            kind,
            step=step,
            skill_id=self.snapshot.skill_id,
            skill_version=self.snapshot.version,
            skill_trigger=trigger,
            detail=detail or self.reason,
        )

    def check_active(self) -> None:
        """Check the current grant without reloading or replacing the pinned body."""
        if not self.registry.still_authorized(self.snapshot, self.revocations):
            raise SkillRevoked(f"技能 {self.ref} 已停用或不可用，本轮已停止")


def split_selector(prompt: str) -> tuple[str | None, str]:
    """Recognize a selector even when the user is still composing the task."""
    if not prompt.lstrip().startswith("$"):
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
    return ref, task[0] if task else ""


def parse_invocation(prompt: str, policy: SkillPolicy) -> tuple[str | None, str]:
    """Separate the leading selector from the task before memory lookup and replay."""
    if policy.activation == "off":
        return None, prompt
    ref, task = split_selector(prompt)
    if ref is not None and not task:
        raise ValueError("请在技能名称后用空格分隔并写明本轮任务")
    return ref, task


def activate(
    ref: str,
    registry: SkillRegistry,
    tools: Sequence[Tool],
    tool_policy: ToolPolicy,
    *,
    events: RunEvents = NO_EVENTS,
) -> ActiveSkill:
    item = None
    reason = "unresolved"
    try:
        item = registry.get(ref)
        reason = "unavailable" if item.enabled else "disabled"
        snapshot = registry.resolve(item.id)
        reason = "requirements"
        check_requirements(snapshot.document, tools, tool_policy)
    except ValueError:
        events.emit(
            "skill.skipped",
            step=1,
            skill_trigger="explicit",
            detail=reason,
            skill_id=item.id if item else None,
            skill_version=item.version if item else None,
        )
        raise
    return ActiveSkill(item.ref, snapshot, registry, revocations=item.revocations)


@dataclass
class SkillChoices:
    """Only these reviewed versions may be selected during the first model step."""

    candidates: tuple[ActiveSkill, ...]
    selected: ActiveSkill | None = None
    attempted: ActiveSkill | None = None
    skip_reason: str = "selection_rejected"

    def skipped(self, events: RunEvents, reason: str | None = None) -> None:
        if self.attempted:
            self.attempted.emit(
                events, "skill.skipped", 1, detail=reason or self.skip_reason
            )
        else:
            events.emit(
                "skill.skipped",
                step=1,
                skill_trigger="skill_view",
                detail=reason or self.skip_reason,
            )


def suggest(
    prompt: str,
    registry: SkillRegistry,
    tools: Sequence[Tool],
    tool_policy: ToolPolicy,
    *,
    events: RunEvents = NO_EVENTS,
) -> ActiveSkill | SkillChoices | None:
    """Leave ordinary questions alone and never use the model as a separate router."""

    def skip(reason: str) -> None:
        events.emit("skill.skipped", step=1, skill_trigger="auto", detail=reason)

    if len(prompt) > 4000 or re.search(
        r"什么是|是什么|什么意思|不要使用|不用技能|(?:^|\s)(what (?:is|are)|define|do not use|don't use)\b",
        normalize(prompt),
    ):
        return skip("query_filtered")
    try:
        matches = search_skills(registry, prompt)
        eligible = []
        for hit in matches:
            try:
                snapshot = registry.resolve(hit.item.id)
                if snapshot.version != hit.item.version:
                    continue
                check_requirements(snapshot.document, tools, tool_policy)
            except ValueError:
                continue
            eligible.append((hit, snapshot))
            if len(eligible) == VISIBLE_LIMIT:
                break
    except sqlite3.OperationalError:
        logger.warning("技能索引暂不可用，跳过本轮自动检索")
        return skip("index_unavailable")
    if not eligible:
        return skip("no_eligible_skill" if matches else "no_match")
    first, snapshot = eligible[0]
    rival = eligible[1][0] if len(eligible) > 1 else None
    # Even a large category/description boost cannot settle two literal matches.
    if first.strong and (
        rival is None or (rival.reason == "lexical" and first.score - rival.score >= 15)
    ):
        return ActiveSkill(
            first.item.ref, snapshot, registry, first.reason, first.item.revocations
        )
    return SkillChoices(
        tuple(
            ActiveSkill(
                hit.item.ref, version, registry, "skill_view", hit.item.revocations
            )
            for hit, version in eligible
        )
    )
