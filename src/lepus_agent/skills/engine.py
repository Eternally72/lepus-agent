"""Select a single approved skill from the current user message."""

import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field

from lepus_agent.events import NO_EVENTS, RunEvents
from lepus_agent.shared.lexical import normalize
from lepus_agent.tools import Tool, ToolPolicy

from .frontmatter import SkillFormatError, validate_name
from .policy import SkillPolicy, check_requirements
from .retrieval import VISIBLE_LIMIT, SkillMatch, search_skills, unique_label
from .store import SkillInfo, SkillRegistry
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

    def load(self, events: RunEvents, step: int) -> None:
        """Recheck the grant after selection and before the first model request."""
        try:
            self.check_active()
        except SkillRevoked:
            self.emit(events, "skill.skipped", step, detail="revoked")
            raise
        self.emit(events, "skill.loaded", step)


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


_NO_AUTO = re.compile(
    r"什么是|是什么|什么意思|(?:不(?:要|再)?|别|禁止|无需)(?:使用|启用|调用|加载|用)|"
    r"(?:跳过|禁用|停用|关闭)(?:全部|所有)?技能|"
    r"\b(?:what (?:is|are)|define|(?:do not|don['’]t|never) (?:use|load|run|invoke))\b"
)
_MENTION = re.compile(
    r"(?:跳过|禁用|停用|卸载|关闭|启用|解释|介绍|翻译|查看|删除|更新)(?:一下)?(?:技能)?\s*$|"
    r"\b(?:skip|disable|enable|uninstall|explain|describe|translate|remove|update)"
    r"\s+(?:the\s+)?(?:(?:name|word|skill)\s+)?(?:of\s+)?$"
)
_COUNT = r"[几一二两三四五六七八九十百\d]+"
_TEXT_NOUN = (
    r"(?:这个|这一|的)?(?:名字|名称|单词)|(?:这|那)(?:个词|段文字|个短语|"
    rf"{_COUNT}个(?:字|词|字符))"
)
_QUOTED = r"""["'「『“‘`][^"'「」『』“”‘’`\n]{1,200}["'」』”’`]"""
_LITERAL_TEXT = re.compile(
    rf"\b(?:word|phrase|string|text)\s+{_QUOTED}|"
    rf"{_QUOTED}\s*(?:{_TEXT_NOUN}|字样|加粗|(?:排|分|拆)成{_COUNT}行)"
)


def _mention_only(query: str, item: SkillInfo, topic: str = "") -> bool:
    """Distinguish acting on a skill's name from using it to act on a document."""
    for label in (item.ref, item.name, *item.aliases, *item.local_aliases, topic):
        if not label:
            continue
        before, found, after = query.partition(normalize(label))
        if not found:
            continue
        if _MENTION.search(before.rstrip("\"'「『“‘`$")):
            return True
        if re.match(_TEXT_NOUN, after.lstrip(" \"'」』”’`")):
            return True
    return False


async def suggest(
    prompt: str,
    registry: SkillRegistry,
    tools: Sequence[Tool],
    tool_policy: ToolPolicy,
    *,
    semantic: bool = False,
    events: RunEvents = NO_EVENTS,
) -> ActiveSkill | SkillChoices | None:
    """Leave ordinary questions alone and never use the model as a separate router."""

    def skip(reason: str) -> None:
        events.emit("skill.skipped", step=1, skill_trigger="auto", detail=reason)

    query = normalize(prompt[:4000])
    if len(prompt) > 4000 or _NO_AUTO.search(query):
        return skip("query_filtered")

    def check(hit: SkillMatch) -> SkillVersion | None:
        if (hit.topic or hit.reason != "lexical") and _mention_only(
            query, hit.item, hit.topic
        ):
            return None
        try:
            snapshot = registry.resolve(hit.item.id)
            if snapshot.version != hit.item.version or (
                hit.reason == "semantic" and registry.get(hit.item.id) != hit.item
            ):
                return None
            check_requirements(snapshot.document, tools, tool_policy)
            return snapshot
        except ValueError:
            return None

    try:
        # Remove only the text being typeset. It could match another skill's
        # description too, or the same alias could be invoked later in the task.
        query, quoted = _LITERAL_TEXT.subn(" ", query)
        if (label := unique_label(registry, query)) and (snapshot := check(label)):
            return ActiveSkill(
                label.item.ref, snapshot, registry, label.reason, label.item.revocations
            )
        matches = search_skills(registry, query)
        if semantic and not matches and not quoted:
            from .similarity import related_lessons

            matches = await related_lessons(registry, prompt)
            if not matches:
                from .catalog import related_description

                matches = await related_description(registry, prompt)
        eligible = []
        for hit in matches:
            if not (snapshot := check(hit)):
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
