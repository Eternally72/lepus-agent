import logging
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Literal

from lepus_agent.core.context import (
    DEFAULT_BUDGET,
    ContextBudget,
    ContextBudgetExceeded,
    TurnContext,
)
from lepus_agent.core.prompt import DEFAULT_IDENTITY, FINAL_ANSWER, NO_PROGRESS
from lepus_agent.events import NO_EVENTS, RunEvents
from lepus_agent.provider.base import (
    AssistantMessage,
    Message,
    ModelProvider,
    ProviderError,
    TextMessage,
)
from lepus_agent.provider.observed import dispatch, observed
from lepus_agent.provider.streaming import RequestStream, StreamSink, current_stream
from lepus_agent.shared.references import MemoryReference
from lepus_agent.tasks.evidence import Evidence
from lepus_agent.tasks.verification import (
    Verification,
    assess_answer,
    requests_file_change,
)
from lepus_agent.tools import Tool, ToolPolicy, ToolRegistry, execute_calls
from lepus_agent.tools.base import ToolResult, ToolResultSink
from lepus_agent.tools.progress import Progress
from lepus_agent.tracing import Observer, Trace, trace_for

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from lepus_agent.sessions.execution import Execution
    from lepus_agent.skills.engine import ActiveSkill, SkillChoices
    from lepus_agent.tasks.snapshots import Journal


class StepLimitExceeded(RuntimeError):
    """The model requested more tools on the last allowed step."""


class ToolLoopDetected(StepLimitExceeded):
    """The provider ignored the final answer-only request after a stalled cycle."""


@dataclass(frozen=True)
class TurnResult:
    """Only the new, complete messages, including the final assistant reply."""

    answer: str
    messages: tuple[Message, ...]
    replayed_turns: int = 0
    verification: str = "none"
    loop_period: int = 0
    unmet: bool = False


async def run_turn(
    prompt: str,
    provider: ModelProvider,
    *,
    tools: Sequence[Tool] = (),
    max_steps: int = 3,
    detect_loops: bool = True,
    system_prompt: str = DEFAULT_IDENTITY,
    history: Sequence[Message] = (),
    budget: ContextBudget = DEFAULT_BUDGET,
    events: RunEvents = NO_EVENTS,
    on_delta: StreamSink | None = None,
    on_tool_result: ToolResultSink | None = None,
    policy: ToolPolicy | None = None,
    references: Callable[[], Sequence[str | MemoryReference]] | None = None,
    planned_references: Sequence[dict] = (),
    request_view: Callable[[Sequence[Message]], Sequence[Message]] | None = None,
    on_injected: Callable[[Sequence[MemoryReference]], None] | None = None,
    cache_history: bool = False,
    on_trace: Observer | Trace | None = None,
    summary: Callable[[int], str] | None = None,
    skill: ActiveSkill | SkillChoices | None = None,
    journal: Journal | None = None,
    verification: Callable[[], Verification] | None = None,
    purpose: Literal["main", "subagent", "memory_extraction"] = "main",
    execution: Execution | None = None,
) -> TurnResult:
    """Run one turn without changing the supplied history."""
    trace = trace_for(on_trace, events.turn_id)
    provider = observed(provider, trace, purpose)
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError("max_steps 必须大于零")

    if type(detect_loops) is not bool:
        raise ValueError("detect_loops 必须为布尔值")
    progress = Progress() if detect_loops else None
    stalled = 0
    evidence = Evidence()
    file_change = requests_file_change(prompt)
    if journal:
        evidence.receipts.update(journal.receipts)
    tool_events = evidence.observe(events)
    verification = verification or evidence.verification

    def make_context(
        registry: ToolRegistry,
        active: ActiveSkill | None = None,
        *,
        final: bool = False,
    ) -> TurnContext:
        return TurnContext(
            TextMessage(
                "system",
                system_prompt
                + ("\n\n" + NO_PROGRESS if stalled else "")
                + ("\n\n" + FINAL_ANSWER if final else ""),
            ),
            history,
            () if final else registry.visible(policy),
            budget,
            references,
            summary,
            skill=active,
            cache_history=cache_history,
        )

    messages: list[Message] = [TextMessage("user", prompt)]
    registry = ToolRegistry(tools)
    context = make_context(registry)
    active = choices = None
    if skill is not None:
        from lepus_agent.skills.engine import ActiveSkill, SkillChoices

        active = skill if isinstance(skill, ActiveSkill) else None
        choices = skill if isinstance(skill, SkillChoices) else None
    selector = None
    loaded = False
    if active:
        active.emit(events, "skill.selected", 1)
        if active.reason == "explicit" or context.fits_skill(active, messages):
            context = make_context(registry, active)
        else:
            logger.info("上下文预算不足，跳过自动匹配的技能")
            active.emit(events, "skill.skipped", 1, detail="budget")
            active = None
    elif choices:
        from lepus_agent.tools.skills import skill_view_tool

        if max_steps >= 3:
            selector = skill_view_tool(choices, context, messages)
        if not selector:
            choices.skipped(events, "step_limit" if max_steps < 3 else "budget")
        elif policy and not policy.can_request(selector):
            choices.skipped(events, "permission_denied")
            selector = None
        else:
            registry = ToolRegistry([*tools, selector])
            context = make_context(registry)
    if policy is not None:
        policy.validate(registry)

    replayed = journal.replayed if journal else 0

    async def request(step: int) -> AssistantMessage:
        nonlocal loaded, replayed
        check_active = active.check_active if active else None
        if journal:
            journal.boundary()
        logger.debug("请求模型，第 %d/%d 步", step, max_steps)
        try:
            with trace.span("context.prepare") as info:
                # A tool may have superseded an earlier result. Keep the durable
                # receipts intact and budget only the copy intended for this request.
                current = request_view(messages) if request_view else messages
                outbound = context.prepare(
                    current,
                    details=info if trace else None,
                    planned=planned_references,
                    on_injected=on_injected,
                )
        except ContextBudgetExceeded:
            if active and not loaded:
                active.emit(events, "skill.skipped", step, detail="budget")
            raise
        if active and not loaded:
            active.load(events, step)
            loaded = True

        def start(step=step, check=check_active) -> None:
            events.emit("model.started", step=step)
            if check:
                check()

        # Each request replays a suffix of complete turns. A later tool result
        # can reduce it, so keep the union of what the model actually saw.
        replayed = max(
            replayed,
            sum(
                isinstance(m, TextMessage) and m.role == "user"
                for m in outbound[1 : -len(current)]
            ),
        )
        stream = (
            RequestStream(step, on_delta)
            if on_delta
            and purpose == "main"
            and not file_change
            and evidence.can_preview_answer()
            else None
        )
        with current_stream.set(stream):
            reply = await dispatch(
                provider, outbound, tools=context.tools, on_start=start
            )
        if check_active:
            check_active()
        if (
            journal
            and (reply.tool_calls or reply.content)
            and not (stalled and reply.tool_calls)
        ):
            journal.accepted(reply, replayed)
        return reply

    def before_execution():
        if active:
            active.check_active()
        if journal:
            journal.boundary()

    for step in range(1, max_steps + 1):
        with trace.span("turn.step", step=step) as info:
            reply = journal.reply(step) if journal else None
            if reply is None:
                reply = await request(step)
                if execution and reply.tool_calls:
                    execution.message(step, reply)
            messages.append(reply)
            if (
                selector
                and choices
                and not any(
                    call.name == selector.definition.name for call in reply.tool_calls
                )
            ):
                choices.skipped(events, "not_selected")
                choices = None
            if not reply.tool_calls:
                if not reply.content:
                    raise ProviderError("模型回复缺少文本或工具调用")
                check = verification() if step > 1 else Verification()
                status = check.status
                answer, unmet = assess_answer(
                    reply.content, check, file_change=file_change
                )
                if status != "none":
                    info["verification"] = status
                if answer != reply.content:
                    messages[-1] = replace(
                        reply, content=answer, reasoning_content=None
                    )
                    info["answer_adjusted"] = True
                    events.emit("task.answer_adjusted", step=step, detail=status)
                if execution:
                    execution.message(step, messages[-1])
                return TurnResult(
                    answer, tuple(messages), replayed, status, stalled, unmet
                )
            if stalled:
                pattern = "重复" if stalled == 1 else "交替"
                raise ToolLoopDetected(
                    f"工具{pattern}调用没有新信息，模型仍请求工具，已停止本轮执行"
                )
            if step == max_steps:
                break

            calls = {c.id: c for c in reply.tool_calls} if on_tool_result else {}

            def record(result: ToolResult, step=step, calls=calls):
                if execution:
                    execution.message(step, result)
                if journal:
                    journal.finished(result)
                if on_tool_result and purpose == "main":
                    # Keep local results separate from metadata-only run events.
                    with suppress(Exception):
                        on_tool_result(step, calls[result.tool_call_id], result)

            results = await execute_calls(
                reply.tool_calls,
                registry,
                policy=policy,
                events=tool_events,
                step=step,
                check_active=before_execution,
                trace=trace,
                reuse=partial(journal.reuse, step) if journal else None,
                finished=record,
            )
            messages.extend(results)
            if progress:
                approved = any(
                    evidence.approved(step, call.id) for call in reply.tool_calls
                )
                stalled = progress.observe(reply.tool_calls, results, approved=approved)
            if stalled:
                info["loop_period"] = stalled
                events.emit(
                    "task.loop_detected",
                    step=step,
                    detail="repeat" if stalled == 1 else "alternating",
                )
            if selector:
                # A selection is only available on the first request, even if ignored.
                selector = None
                if choices:
                    active = choices.selected
                    if active:
                        active.emit(events, "skill.selected", step)
                    else:
                        choices.skipped(events)
                registry = ToolRegistry(tools)
                context = make_context(registry, active)
            # No execution slot after the final request. Rebuild so the
            # instructions and the tool budget agree with the wire request.
            if (
                stalled
                or step + 1 == max_steps
                and all(
                    (tool := registry.get(call.name)) is not None
                    and tool.final_answer_on_limit
                    for call in reply.tool_calls
                )
            ):
                context = make_context(registry, active, final=True)

    raise StepLimitExceeded(f"达到模型请求上限（{max_steps} 次），模型仍请求调用工具")


async def run(
    prompt: str,
    provider: ModelProvider,
    *,
    tools: Sequence[Tool] = (),
    max_steps: int = 3,
    system_prompt: str = DEFAULT_IDENTITY,
    history: list[Message] | None = None,
    budget: ContextBudget = DEFAULT_BUDGET,
    events: RunEvents = NO_EVENTS,
    policy: ToolPolicy | None = None,
) -> str:
    """Answer one prompt and append the completed turn to the caller's history."""
    result = await run_turn(
        prompt,
        provider,
        tools=tools,
        max_steps=max_steps,
        system_prompt=system_prompt,
        history=history or (),
        budget=budget,
        events=events,
        policy=policy,
    )
    if history is not None:
        history.extend(result.messages)
    return result.answer
