"""Bind model-selected procedures to the user's own words."""

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from lepus_agent.provider.base import AssistantMessage, Message, ToolResult
from lepus_agent.storage.migration import schema_version

from .observation import teachable
from .sources import UserSource, locate_quote

TOOL = "learn_procedure"
type LessonMode = Literal["inline", "deferred"]
RECEIPT = "本轮完成后核对流程依据。尚未创建或启用技能。"
_END = re.compile(r"[。！？\n]|[.!?](?=\s|$)")
_CLAUSE = re.compile(r"[,，;；]")
# An explicit request can delimit an adjacent list. Only a grounded model
# selection may turn it into evidence, never the delimiter or a tool failure.
_SAVE = re.compile(
    r"^(?:请|帮我|把|将).{0,80}?(?:保存|记|做|整理|提炼|沉淀|转)(?:成|为)(?:一个|一项|可复用的)?技能"
    r"|^(?:please )?(?:save|turn|record|make)\b.{0,80}\b(?:as|into) (?:a )?(?:reusable )?skill\b",
    re.IGNORECASE,
)
_OUTLINE = re.compile(
    r"(?:步骤|流程|惯例|清单|\b(?:routine|procedure|steps|checklist)\b)[^:：]*(?P<divider>[:：]).+[,，、].+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Outline:
    start: int
    divider: int
    end: int
    stop: int

    def contains(self, topic: bool, start: int, stop: int) -> bool:
        if topic:
            return self.start <= start < stop <= self.divider
        return self.divider < start < stop <= self.end

    def actions(self, prompt: str, steps: list[str]) -> list[str]:
        """Expand uniquely aligned excerpts, never fill in an omitted action."""
        body = (
            prompt[self.divider + 1 : self.end]
            .strip()
            .removesuffix("。")
            .removesuffix(".")
        )
        parts = [part.strip() for part in re.split("[,，、]", body)]
        if len(steps) == len(parts) and all(
            isinstance(step, str)
            and len(step.strip()) >= 2
            and step in part
            and body.count(step) == 1
            for step, part in zip(steps, parts, strict=True)
        ):
            return parts
        # A quoted step itself may contain list punctuation. Accept a
        # different grouping only if the complete original wording survives.
        if all(isinstance(s, str) for s in steps) and re.split(
            "[,，、]", body
        ) == re.split("[,，、]", ",".join(steps)):
            return steps
        raise ValueError("请逐项引用流程的全部操作，保留条件和文件名")


def _begin(prompt: str, sentence: int, anchor: int) -> int:
    """Preserve text before the clause containing the topic, at original offsets."""
    starts = [m.start() for m in _CLAUSE.finditer(prompt, sentence, anchor)]
    return starts[-1] if starts else sentence


def requested_outline(prompt: str) -> Outline | None:
    """Isolate one explicitly labelled list and its adjacent save request."""
    if not teachable(prompt):
        return None
    ends = [0, *(m.end() for m in _END.finditer(prompt))]
    if ends[-1] < len(prompt):
        ends.append(len(prompt))
    found = []
    for i in range(1, len(ends)):
        request = prompt[ends[i - 1] : ends[i]].strip()
        if not _SAVE.match(request):
            continue
        for j in (i, i - 1):
            if not j:
                break
            line = prompt[ends[j - 1] : ends[j]]
            if marker := _OUTLINE.search(line):
                start = ends[j - 1]
                if i != j:
                    split = _begin(prompt, start, start + marker.start())
                    # Keep a short or detached subject with the heading, e.g.
                    # “日报，按以下流程”. Never narrow the list of actions.
                    if len(prompt[start:split].strip()) >= 6:
                        start = split
                found.append(
                    Outline(
                        start,
                        ends[j - 1] + marker.start("divider"),
                        ends[j],
                        ends[i],
                    )
                )
                break
    return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class Lesson:
    topic: str
    steps: tuple[str, ...]
    demonstrated_by: tuple[str, ...] = ()

    def digest(self, prompt: str = "") -> str:
        """Bind observations to the full statement, but group by the scoped steps."""
        data = [prompt, self.topic, self.steps]
        if prompt and self.demonstrated_by:
            data.append(self.demonstrated_by)
        return sha256(json.dumps(data).encode()).hexdigest()

    def span(self, prompt: str) -> tuple[int, int]:
        """Keep the entire instruction out of fact extraction, including its lead-in."""
        first = prompt.index(self.topic)
        last = prompt.index(self.steps[-1]) + len(self.steps[-1])
        start = max(
            (m.end() for m in _END.finditer(prompt) if m.end() <= first), default=0
        )
        end = _END.search(prompt, last)
        separator = _CLAUSE.match(prompt, last)
        stop = separator or end
        return _begin(prompt, start, first), stop.end() if stop else len(prompt)


def exclusion(
    prompt: str, messages: Sequence[Message], *, requested: bool = False
) -> tuple[int, int] | None:
    """Keep a direct request or a successfully quoted procedure out of facts."""
    outline = requested_outline(prompt) if requested else None
    explicit = (outline.start, outline.stop) if outline else None
    # Call IDs are unique within one assistant message, not across steps.
    calls = []
    pending = {}
    for message in messages:
        if isinstance(message, AssistantMessage):
            pending = {c.id: c for c in message.tool_calls if c.name == TOOL}
        elif isinstance(message, ToolResult):
            call = pending.pop(message.tool_call_id, None)
            if call and message.content == RECEIPT:
                calls.append(call)
    if len(calls) == 1:
        try:
            selected = select(prompt, **json.loads(calls[0].arguments)).span(prompt)
            if explicit and explicit[0] <= selected[0] and selected[1] <= explicit[1]:
                return explicit
            return selected
        except ValueError, TypeError, RecursionError:
            pass
    return explicit


def select(
    prompt: str,
    *,
    topic: str,
    steps: list[str],
    demonstrated_by: list[str] | None = None,
) -> Lesson:
    if not teachable(prompt) or type(steps) is not list or not 2 <= len(steps) <= 6:
        raise ValueError("只接受用户明确传授的 2 到 6 步长期流程")
    cursor = 0
    outline = requested_outline(prompt)
    if outline:
        steps = outline.actions(prompt, steps)
    for index, part in enumerate([topic, *steps]):
        if (
            not isinstance(part, str)
            or not 2 <= len(part) <= 100
            or part != part.strip()
            or not part.isprintable()
        ):
            raise ValueError("场景和每步都需逐字引用 2 到 100 字的单行原文")
        start, end = locate_quote(prompt, part, unique=True)
        if outline and not outline.contains(index == 0, start, end):
            raise ValueError(
                "场景和操作必须取自用户给出的流程，不能引用周边事实或保存请求"
            )
        if start < cursor:
            raise ValueError("场景和步骤必须按用户原话顺序出现，不能重叠或重复")
        cursor = end
    if demonstrated_by is not None and (
        not isinstance(demonstrated_by, list)
        or not 2 <= len(demonstrated_by) <= 6
        or not all(
            isinstance(name, str) and re.fullmatch("[a-z_]{1,32}", name)
            for name in demonstrated_by
        )
    ):
        raise ValueError("只读示范需要按本轮执行顺序列出 2 到 6 个工具名称")
    return Lesson(topic, tuple(steps), tuple(demonstrated_by or ()))


def from_turn(db: sqlite3.Connection, source: UserSource) -> Lesson | None:
    """An assistant's statement, a denied call or a failed guess is never evidence."""
    rows = db.execute(
        """SELECT json_extract(c.value,'$.arguments') FROM run_events e
        JOIN turns t ON t.turn_id=e.turn_id
        JOIN json_each(t.messages) m JOIN json_each(m.value,'$.tool_calls') c
        WHERE e.turn_id=? AND e.tool_name=? AND e.kind='tool.succeeded'
        AND t.workspace=? AND t.session_id=? AND e.session_id=t.session_id
        AND json_extract(m.value,'$.role')='assistant'
        AND e.step=(SELECT count(*) FROM json_each(t.messages) a
                    WHERE a.key<=m.key AND json_extract(a.value,'$.role')='assistant')
        AND json_extract(c.value,'$.name')=e.tool_name
        AND json_extract(c.value,'$.id')=e.tool_call_id LIMIT 2""",
        (source.turn_id, TOOL, source.workspace, source.session_id),
    ).fetchall()
    if len(rows) != 1 or not source.current(db):
        return None
    try:
        return select(source.text, **json.loads(rows[0][0]))
    except TypeError, ValueError, RecursionError:
        return None


def selected(db: sqlite3.Connection, source: UserSource) -> Lesson | None:
    """Reconstruct the original words and any attested tool names, never file data."""
    if schema_version(db) < 64 or not requested_outline(source.text):
        return None
    row = db.execute(
        "SELECT teaching FROM skill_observed_turns WHERE turn_id=?", (source.turn_id,)
    ).fetchone()
    if not row or not row[0] or not source.current(db):
        return None
    try:
        positions = json.loads(row[0])
        tools = None
        if isinstance(positions, dict):
            if (
                set(positions) != {"quotes", "demonstrated_by"}
                or not positions["demonstrated_by"]
            ):
                return None
            tools = positions["demonstrated_by"]
            positions = positions["quotes"]
        if not isinstance(positions, list) or not 3 <= len(positions) <= 7:
            return None
        parts = []
        for start, end in positions:
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start < end <= len(source.text)
            ):
                return None
            parts.append(source.text[start:end])
        lesson = select(
            source.text, topic=parts[0], steps=parts[1:], demonstrated_by=tools
        )
        return lesson if list(lesson.steps) == parts[1:] else None
    except ValueError, TypeError, RecursionError:
        return None
