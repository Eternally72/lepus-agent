import asyncio
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from uuid import uuid4

from lepus_agent.application.runtime import open_session
from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.core.loop import run_turn
from lepus_agent.core.prompt import build_system_prompt
from lepus_agent.events import RunEvent, RunEvents
from lepus_agent.learning.pipeline import after_turn
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.provider.base import Message, ModelProvider
from lepus_agent.sessions.summary import summarize_prefix
from lepus_agent.skills.engine import activate, parse_invocation, suggest
from lepus_agent.skills.policy import DEFAULT_SKILL_POLICY, SkillPolicy
from lepus_agent.skills.store import SkillRegistry
from lepus_agent.tools import ToolPolicy, ToolRegistry, build_tools
from lepus_agent.tools.skills import requests_install, skill_install_tool

logger = logging.getLogger(__name__)


async def run_agent(
    prompt: str,
    provider: ModelProvider,
    *,
    home: Path,
    workspace: Path,
    session_id: str | None = None,
    budget: ContextBudget = DEFAULT_BUDGET,
    on_event: Callable[[RunEvent], None] | None = None,
    on_answer: Callable[[str], None] | None = None,
    policy: ToolPolicy | None = None,
    memory_policy: MemoryPolicy = DEFAULT_POLICY,
    skill_policy: SkillPolicy = DEFAULT_SKILL_POLICY,
) -> str:
    """Run one turn against a profile and commit its messages on success."""
    if session_id is None:
        session_id = uuid4().hex
    with open_session(home, session_id, workspace) as session:

        def publish(
            event: RunEvent,
            messages: Sequence[Message] | None = None,
            *,
            citations: Sequence[tuple[str | None, int | None]] = (),
        ) -> None:
            if not session.record_event(event, messages, citations=citations):
                return
            if on_event is not None:
                try:
                    on_event(event)
                except Exception:
                    logger.exception("运行事件监听器出错")

        events = RunEvents(session_id, uuid4().hex, publish)
        events.emit("turn.started")
        completed = False
        try:
            memory = MemoryEngine(
                session.db, home, workspace, events.turn_id, memory_policy
            )
            tools = build_tools(
                memory=memory.notes, workspace=workspace, home=home, engine=memory
            )
            tool_policy = (policy or ToolPolicy()).for_memory(memory_policy)
            ref, prompt = parse_invocation(prompt, skill_policy)
            skill = None
            if (
                not ref
                and skill_policy.activation != "off"
                and requests_install(prompt)
            ):
                registry = SkillRegistry(session.db, home, workspace)
                installer = skill_install_tool(registry, tool_policy, events.turn_id)
                # A second model step must not bypass review by reading the local source.
                tool_policy.validate(ToolRegistry(tools))
                tools = (
                    (installer,)
                    if tool_policy.can_request(installer) and tool_policy.review_install
                    else ()
                )
                # The installer retains the full policy for its source and review checks.
                tool_policy = ToolPolicy(confirm=tool_policy.confirm)
            elif ref or skill_policy.activation == "auto":
                registry = SkillRegistry(session.db, home, workspace)
                if ref:
                    skill = activate(ref, registry, tools, tool_policy, events=events)
                else:
                    skill = suggest(prompt, registry, tools, tool_policy, events=events)
            memory.prepare(prompt)
            result = await run_turn(
                prompt,
                provider,
                history=session.load(),
                system_prompt=build_system_prompt(home, workspace),
                tools=tools,
                skill=skill,
                references=memory.references,
                summary=lambda count: summarize_prefix(session, count),
                budget=budget,
                events=events,
                policy=tool_policy,
            )
            publish(
                RunEvent("turn.completed", session_id, events.turn_id),
                result.messages,
                citations=memory.citations(
                    prompt,
                    result.answer,
                    replay=session.replay_inputs(result.replayed_turns),
                )
                if skill_policy.learning != "off" and skill_policy.activation != "off"
                else (),
            )
            completed = True
        except KeyboardInterrupt, asyncio.CancelledError:
            events.emit("turn.cancelled")
            raise
        except Exception as exc:
            events.emit("turn.failed", detail=type(exc).__name__)
            raise
        else:
            # The answer is durable. Deliver it once before optional learning
            # can suspend or be cancelled, without putting text in run_events.
            if on_answer is not None:
                on_answer(result.answer)
        finally:
            await after_turn(
                session.db,
                home,
                workspace,
                events,
                prompt,
                provider,
                completed=completed,
                memory=memory_policy,
                skills=skill_policy,
                tools=policy,
                budget=budget,
            )
        return result.answer
