"""Three isolated runs per example using the production router and turn loop."""

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path

from lepus_agent.core.context import ContextBudget, ContextBudgetExceeded
from lepus_agent.core.loop import StepLimitExceeded, run_turn
from lepus_agent.core.prompt import DEFAULT_IDENTITY
from lepus_agent.events import RunEvent, RunEvents
from lepus_agent.memory.history import SessionHistory
from lepus_agent.provider.base import (
    AssistantMessage,
    Message,
    ModelProvider,
    ProviderTimeout,
    TextMessage,
    replay_fields,
)
from lepus_agent.shared.lexical import normalize
from lepus_agent.tools import ToolCall, ToolDefinition, ToolPolicy, ToolResult
from lepus_agent.tools.read_file import fixture_reader

from .engine import activate, suggest
from .fixtures import GROUPS, Example, Suite
from .generation import SkillCandidate
from .models import SkillDocument
from .store import SkillInfo, SkillRegistry

MAX_STEPS = 3
MAX_TOOL_CALLS = 8
TIMEOUT = 30
ARMS = {"baseline": "无技能", "current": "当前版", "candidate": "候选版"}
SYSTEM = DEFAULT_IDENTITY + " 仅使用本轮提供的材料和工具。不要声称已完成未执行的操作。"


class _Library(SkillRegistry):
    """A separate, read-only FTS corpus per arm. No managed skill files."""

    def __init__(self, db: sqlite3.Connection):
        SessionHistory(db, "trial")
        super().__init__(db, Path.cwd(), Path.cwd())
        self.pinned: dict[int, str] = {}

    def add(
        self, scope: str, doc: SkillDocument, aliases: tuple[str, ...] = ()
    ) -> None:
        with self.db:
            item = self._save(scope, doc, "user")
        self.pinned[item.id] = doc.content_hash
        if aliases:
            self.set_local_aliases(item.ref, aliases, version=1)
        self.set_enabled(item.ref, True, version=1)

    def _check_file(self, item: SkillInfo) -> None:
        if self.pinned.get(item.id) != item.content_hash:
            raise ValueError("评测快照不一致")


class Replay:
    """Offline instruction trace. Has no reference to expected answers or labels."""

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        for tool in tools:
            if tool.name == "skill_view":
                first = next(iter(json.loads(tool.description.splitlines()[-1])))
                call = ToolCall("select", "skill_view", json.dumps({"ref": first}))
                return AssistantMessage(tool_calls=(call,))
        prompt = next(
            m.content
            for m in messages
            if isinstance(m, TextMessage) and m.role == "user"
        )
        results = [
            m.content
            for m in messages
            if isinstance(m, ToolResult) and m.tool_call_id != "select"
        ]
        names = re.findall(r"\bread_file\s+([\w-][\w.-]*)", prompt)
        if names and not results:
            return AssistantMessage(
                tool_calls=tuple(
                    ToolCall(str(i), "read_file", json.dumps({"path": name}))
                    for i, name in enumerate(names)
                )
            )
        system = messages[0].content
        # Report only the loaded instructions and mock observations, never the prompt.
        body = (
            system.partition("## 本轮技能 ")[2]
            .partition("\n\n")[2]
            .rpartition("\n## 本轮技能结束")[0]
        )
        return AssistantMessage("\n".join([body, *results]).strip() or "无指令")


@dataclass(frozen=True)
class Trial:
    route: str
    issues: tuple[str, ...]
    requests: int
    tool_calls: int
    input_bytes: int
    output_bytes: int
    reported: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # Original step numbers explicitly required by this task but absent from
    # the answer. Do not persist the answer or the expected fragments.
    missed_steps: tuple[int, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.issues


@dataclass(frozen=True)
class Comparison:
    kind: str
    direct: bool
    baseline: Trial
    current: Trial
    candidate: Trial

    @property
    def regression(self) -> bool:
        return self.current.passed and not self.candidate.passed

    @property
    def improvement(self) -> bool:
        return self.candidate.passed and not self.current.passed


def _size(payload: object) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


class _Meter:
    def __init__(self, provider: ModelProvider, check: Callable[[], None]):
        self.provider = provider
        self.check = check
        self.requests = self.tool_calls = self.input_bytes = self.output_bytes = 0
        self.reported = self.input_tokens = self.output_tokens = 0

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        self.check()
        self.requests += 1
        self.input_bytes += _size(
            [replay_fields(m) for m in messages] + [asdict(t) for t in tools]
        )
        try:
            async with asyncio.timeout(TIMEOUT):
                reply = await self.provider.complete(messages, tools=tools)
        except TimeoutError as exc:
            raise ProviderTimeout("评测模型请求超时，未保存不完整的报告") from exc
        self.tool_calls += len(reply.tool_calls)
        self.output_bytes += _size(replay_fields(reply))
        if reply.usage:
            self.reported += 1
            self.input_tokens += reply.usage.input_tokens
            self.output_tokens += reply.usage.output_tokens
        if self.tool_calls > MAX_TOOL_CALLS:
            raise StepLimitExceeded("超出模拟工具调用上限")
        return reply


def _grade(case: Example, answer: str) -> list[str]:
    text = normalize(answer)
    problems = []
    offset = 0
    for part in case.require:
        index = text.find(part, offset)
        if index < 0:
            problems.append("missing")
            break
        offset = index + len(part)
    if any(part in text for part in case.forbid):
        problems.append("forbidden")
    return problems


async def _run(
    case: Example,
    library: _Library | None,
    target: str | None,
    meter: _Meter,
    budget: ContextBudget,
    targets: dict[int, str],
) -> Trial:
    events: list[RunEvent] = []
    log = RunEvents(sink=events.append)
    reads: set[str] = set()
    tools = (fixture_reader(dict(case.files), reads),)
    policy = ToolPolicy()
    issues = []
    missed = ()
    skill = None
    try:
        if library:
            if case.direct:
                if target:
                    skill = activate(target, library, tools, policy, events=log)
            else:
                skill = suggest(case.prompt, library, tools, policy, events=log)
        result = await run_turn(
            case.prompt,
            meter,
            system_prompt=SYSTEM,
            skill=skill,
            tools=tools,
            policy=policy,
            budget=budget,
            max_steps=MAX_STEPS,
            events=log,
        )
    except ContextBudgetExceeded:
        issues.append("budget")
    except StepLimitExceeded:
        issues.append("limit")
    except ValueError:
        issues.append("invalid")
    else:
        issues.extend(_grade(case, result.answer))
        if targets:
            text = normalize(result.answer)
            missed = tuple(n for n, part in targets.items() if part not in text)
        if reads != set(dict(case.files)):
            issues.append("files")

    if any(e.kind in {"tool.failed", "tool.denied"} for e in events):
        issues.append("tool")
    if any(e.kind == "skill.skipped" and e.detail == "budget" for e in events):
        issues.append("budget")
    route = "none"
    for event in events:
        if event.kind == "skill.loaded":
            route = (
                "target" if library.get(event.skill_id).ref == target else "neighbor"
            )
    expected = "target" if target else "none"
    if case.kind == "unrelated":
        expected = "none"
    elif case.kind == "neighbor" and library:
        expected = "neighbor"
    if route != expected:
        issues.append("route")
    return Trial(
        route,
        tuple(dict.fromkeys(issues)),
        meter.requests,
        meter.tool_calls,
        meter.input_bytes,
        meter.output_bytes,
        meter.reported,
        meter.input_tokens,
        meter.output_tokens,
        missed,
    )


async def compare(
    candidate: SkillCandidate,
    suite: Suite,
    aliases: tuple[str, ...],
    provider: ModelProvider,
    budget: ContextBudget,
    check: Callable[[], None],
    progress: Callable[[str], None] | None = None,
) -> tuple[Comparison, ...]:
    """Equivalent model settings, tools and prompts. No session, notes or memory."""
    if suite.neighbor.name == candidate.document.name:
        raise ValueError("相邻技能不能与目标技能同名")
    base = candidate.base.document if candidate.base else None
    with ExitStack() as stack:
        arms = [(None, None)]
        for doc in (base, candidate.document):
            db = sqlite3.connect(":memory:")
            stack.callback(db.close)
            library = _Library(db)
            library.add("project", suite.neighbor)
            if doc:
                library.add(candidate.target.split("/")[0], doc, aliases)
            db.execute("PRAGMA query_only=ON")
            arms.append((library, candidate.target if doc else None))
        comparisons = []
        for index, case in enumerate(suite.cases, 1):
            targets = {
                edit.number: normalize(edit.text)
                for edit in candidate.edits
                if case.kind == "trigger" and normalize(edit.text) in case.require
            }
            trials = []
            for label, (library, target) in zip(ARMS.values(), arms, strict=True):
                await asyncio.sleep(0)
                if progress:
                    progress(
                        f"隔离评估 {index}/{len(suite.cases)} · {GROUPS[case.kind]} · {label}"
                    )
                trials.append(
                    await _run(
                        case, library, target, _Meter(provider, check), budget, targets
                    )
                )
            comparisons.append(Comparison(case.kind, case.direct, *trials))
        return tuple(comparisons)
