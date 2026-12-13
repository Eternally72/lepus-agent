import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget, TurnContext
from lepus_agent.core.prompt import DEFAULT_IDENTITY
from lepus_agent.events import NO_EVENTS, RunEvents
from lepus_agent.provider.base import Message, ModelProvider, ProviderError, TextMessage
from lepus_agent.skills.engine import ActiveSkill, SkillChoices
from lepus_agent.tools import Tool, ToolPolicy, ToolRegistry, execute_calls
from lepus_agent.tools.skills import skill_view_tool

logger = logging.getLogger(__name__)


class StepLimitExceeded(RuntimeError):
    """The model requested more tools on the last allowed step."""


@dataclass(frozen=True)
class TurnResult:
    """Only the new, complete messages, including the final assistant reply."""

    answer: str
    messages: tuple[Message, ...]


async def run_turn(
    prompt: str,
    provider: ModelProvider,
    *,
    tools: Sequence[Tool] = (),
    max_steps: int = 3,
    system_prompt: str = DEFAULT_IDENTITY,
    history: Sequence[Message] = (),
    budget: ContextBudget = DEFAULT_BUDGET,
    events: RunEvents = NO_EVENTS,
    policy: ToolPolicy | None = None,
    references: Callable[[], Sequence[str]] | None = None,
    summary: Callable[[int], str] | None = None,
    skill: ActiveSkill | SkillChoices | None = None,
) -> TurnResult:
    """Run one turn without changing the supplied history."""
    if max_steps < 1:
        raise ValueError("max_steps 必须大于零")

    def make_context(
        registry: ToolRegistry, active: ActiveSkill | None = None
    ) -> TurnContext:
        return TurnContext(
            TextMessage("system", system_prompt),
            history,
            registry.definitions,
            budget,
            references,
            summary,
            skill=active,
        )

    messages: list[Message] = [TextMessage("user", prompt)]
    registry = ToolRegistry(tools)
    context = make_context(registry)
    active = skill if isinstance(skill, ActiveSkill) else None
    choices = skill if isinstance(skill, SkillChoices) else None
    selector = None
    if active:
        if active.reason == "explicit" or context.fits_skill(active, messages):
            context = make_context(registry, active)
        else:
            logger.info("上下文预算不足，跳过自动匹配的技能")
            active = None
    elif choices and max_steps >= 3:
        selector = skill_view_tool(choices, context, messages)
        if selector and policy and not policy.can_request(selector):
            selector = None
        if selector:
            registry = ToolRegistry([*tools, selector])
            context = make_context(registry)
    if policy is not None:
        policy.validate(registry)

    for step in range(1, max_steps + 1):
        check_active = active.check_active if active else None
        logger.debug("请求模型，第 %d/%d 步", step, max_steps)
        outbound = context.prepare(messages)
        events.emit("model.started", step=step)
        if check_active:
            check_active()
        reply = await provider.complete(outbound, tools=context.tools)
        if check_active:
            check_active()
        messages.append(reply)
        if not reply.tool_calls:
            if not reply.content:
                raise ProviderError("模型回复缺少文本或工具调用")
            return TurnResult(reply.content, tuple(messages))
        if step == max_steps:
            break
        messages.extend(
            await execute_calls(
                reply.tool_calls,
                registry,
                policy=policy,
                events=events,
                step=step,
                check_active=check_active,
            )
        )
        if selector and choices:
            # A selection is only available on the first request, even if ignored.
            selector = None
            active = choices.selected
            registry = ToolRegistry(tools)
            context = make_context(registry, active)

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
