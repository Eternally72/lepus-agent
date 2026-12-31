"""Host a complete agent turn, including durable state and post-commit learning."""

import asyncio
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.core.loop import run_turn
from lepus_agent.core.prompt import build_system_prompt
from lepus_agent.events import RunEvent
from lepus_agent.learning import teaching
from lepus_agent.learning.pipeline import (
    ObservationScope,
    after_turn,
    observation_scope,
    queue_allowed,
    withdrawal_allowed,
)
from lepus_agent.memory.dialogue_index import DialogueIndex
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.store import Clock, system_time
from lepus_agent.observability.history import recording
from lepus_agent.observability.limits import TokenLimits, TokenMeter
from lepus_agent.observability.pricing import ModelPrice
from lepus_agent.observability.scope import scope_key
from lepus_agent.provider.base import ModelProvider
from lepus_agent.provider.observed import LimitedProvider
from lepus_agent.provider.runtime import subscription_search
from lepus_agent.provider.streaming import StreamSink
from lepus_agent.skills.policy import DEFAULT_SKILL_POLICY, SkillPolicy
from lepus_agent.tasks.snapshots import MAX_BYTES, Journal, task_target
from lepus_agent.tools import ToolPolicy, build_tools
from lepus_agent.tools.base import Permission, ToolResultSink
from lepus_agent.tools.search import AUTO_SEARCH
from lepus_agent.tracing import Observer, Trace

from .answers import with_followup_status, with_learning_status, with_search_links
from .delegation import with_delegation
from .followups import with_followup
from .memory_review import review
from .resume import bind_context
from .runtime import open_session
from .skill_binding import bind_skills, offer_learning
from .turns import TurnRecorder


async def resume_task(
    number: int, provider: ModelProvider, *, home: Path, workspace: Path, **options
) -> str:
    """Continue a stopped task with fresh host configuration and approvals."""
    if type(number) is not int:
        raise ValueError("请输入有效任务编号")
    return await run_agent(
        "", provider, home=home, workspace=workspace, resume_number=number, **options
    )


async def run_agent(
    prompt: str,
    provider: ModelProvider,
    *,
    home: Path,
    workspace: Path,
    session_id: str | None = None,
    select_session: bool = False,
    budget: ContextBudget = DEFAULT_BUDGET,
    on_event: Callable[[RunEvent], None] | None = None,
    on_delta: StreamSink | None = None,
    on_tool_result: ToolResultSink | None = None,
    on_answer: Callable[[str], None] | None = None,
    policy: ToolPolicy | None = None,
    memory_policy: MemoryPolicy = DEFAULT_POLICY,
    dialogue: DialogueIndex | None = None,
    skill_policy: SkillPolicy = DEFAULT_SKILL_POLICY,
    observation_provider: ModelProvider | None = None,
    max_steps: int = 3,
    detect_loops: bool = True,
    now: Clock = system_time,
    on_trace: Observer | None = None,
    record_runs: bool = False,
    price: ModelPrice | None = None,
    limits: TokenLimits | None = None,
    tool_policy: ToolPolicy | None = None,
    resumable: bool = False,
    resume_number: int | None = None,
) -> str:
    """Run one turn against a profile and commit its messages on success."""
    # Callbacks may change cwd. Preserve the profile path for symlink checks.
    home = home.absolute()
    workspace = workspace.resolve()
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError("max_steps 必须为正整数")
    if type(detect_loops) is not bool:
        raise ValueError("detect_loops 必须为布尔值")
    if type(record_runs) is not bool:
        raise ValueError("record_runs 必须为布尔值")
    if policy is not None and tool_policy is not None:
        raise ValueError("policy 和 tool_policy 不能同时指定")
    policy = tool_policy if tool_policy is not None else policy
    if type(resumable) is not bool:
        raise ValueError("resumable 必须为布尔值")
    if resume_number is not None:
        if prompt:
            raise ValueError("恢复任务使用原问题，不能同时传入新问题")
        original, _ = task_target(resume_number, home=home, workspace=workspace)
        if session_id is not None and session_id != original:
            raise ValueError("任务属于其他会话")
        session_id = original
        resumable = True
    if resumable and len(prompt.encode()) > MAX_BYTES:
        raise ValueError("任务输入超过 2 MiB 限制")
    journal = None
    if session_id is None:
        session_id = uuid4().hex
    if record_runs:
        on_trace = recording(home, workspace, session_id, on_trace, price)
    trace = Trace(on_trace)
    start = perf_counter_ns() if trace else 0
    with trace.span("agent.total", committed=False) as total, ExitStack() as stack:
        with trace.span("database.open"):
            session = stack.enter_context(open_session(home, session_id, workspace))
            if resume_number is not None:
                journal = Journal.restore(
                    session.db, workspace, session_id, resume_number
                )
                journal.check_receipts()
                prompt = journal.prompt
            recorder = TurnRecorder(
                session,
                turn_id=journal.turn_id if journal else None,
                select_session=select_session,
                track_sources=(
                    skill_policy.learning != "off" and skill_policy.activation != "off"
                ),
                on_event=on_event,
            )
            trace.turn_id = recorder.turn_id
        events = recorder.start(
            initial_prompt=prompt if resumable else None, resume=journal is not None
        )
        collecting = queue_allowed(memory_policy, skill_policy, policy, prompt)
        execution = (
            recorder.execution(prompt, journal is not None) if collecting else None
        )
        if execution:
            events = execution.observe(events)
        if resumable and journal is None:
            journal = Journal(session.db, recorder.turn_id)
        if journal:
            limits = limits or TokenLimits(**journal.data.get("limits", {}))
            journal.data["limits"] = asdict(limits)
        if limits is not None or journal:
            meter = TokenMeter(
                limits or TokenLimits(),
                budget,
                trace,
                session.db,
                scope_key(str(workspace)),
                scope_key(session_id),
                used=journal.spent if journal else 0,
                save_usage=journal.save_usage if journal else None,
            )
            provider = LimitedProvider(provider, meter.reserve)
            if observation_provider is not None:
                observation_provider = LimitedProvider(
                    observation_provider, meter.reserve
                )
        completed = False
        scope = ObservationScope()
        try:
            scope = observation_scope(
                session.db,
                workspace,
                session_id,
                prompt,
                skill_policy,
                policy,
                checkpoint=journal.data if journal else None,
                resuming=resume_number is not None,
            )
            if journal and journal.has_pending_calls():
                meter.check_available()
            memory = MemoryEngine(
                session.db,
                home,
                workspace,
                events.turn_id,
                memory_policy,
                session_id=session_id,
                now=now,
                on_trace=trace,
            )
            tool_policy = (policy or ToolPolicy()).for_memory(memory_policy)
            tools = build_tools(
                memory=memory.notes,
                workspace=workspace,
                home=home,
                engine=memory,
                policy=tool_policy,
                hosted_search=subscription_search(provider, trace)
                if tool_policy.search_url == AUTO_SEARCH
                and tool_policy.confirm is not None
                and tool_policy.optional_permission("web_search") == Permission.ASK
                else None,
                tool_event_id=recorder.tool_event_id,
                now=now,
            )
            tools = with_followup(
                tools,
                tool_policy,
                db=session.db,
                workspace=workspace,
                turn_id=events.turn_id,
                memory=memory_policy,
                skills=skill_policy,
                now=now,
            )
            tools = with_delegation(
                tools,
                tool_policy,
                provider,
                budget=budget,
                max_steps=max_steps,
                detect_loops=detect_loops,
                trace=trace,
                execution=execution,
            )
            binding = await bind_skills(
                prompt,
                tools,
                tool_policy,
                skills=skill_policy,
                db=session.db,
                home=home,
                workspace=workspace,
                events=events,
            )
            prompt = binding.prompt
            with trace.span("memory.prepare"):
                if (
                    not memory_policy.summaries
                    or tool_policy.overrides.get("memory_search", Permission.ALLOW)
                    == Permission.ALLOW
                ):
                    await memory.prepare_turn(prompt, dialogue=dialogue)
                if not journal and len(memory.paths) > 1:
                    await review(
                        memory, prompt, binding.policy, provider, budget, trace
                    )
            with trace.span("history.load"):
                history = recorder.history()
            overrides = policy.overrides if policy else {}
            allow_recent = memory_policy.can_extract(overrides)
            system = build_system_prompt(
                home,
                workspace,
                summary_memory=memory_policy.summaries and memory_policy.read != "off",
                automatic_memory=memory_policy.write == "auto"
                and memory_policy.read != "off"
                and allow_recent,
            )
            if scope.active and skill_policy.learning == "auto" and max_steps > 1:
                binding = offer_learning(
                    binding,
                    system,
                    budget,
                    db=session.db,
                    workspace=workspace,
                    session_id=session_id,
                    workflows=scope.workflows,
                    observation_calls=skill_policy.observation_calls,
                )
                system += binding.guidance
            if journal:
                await bind_context(
                    journal,
                    workspace,
                    system,
                    history,
                    binding.tools,
                    binding.policy,
                    memory,
                    binding.skill,
                )
            result = await run_turn(
                prompt,
                provider,
                history=history,
                max_steps=max_steps,
                detect_loops=detect_loops,
                on_trace=trace,
                system_prompt=system,
                tools=binding.tools,
                skill=binding.skill,
                references=memory.context_references,
                cache_history=memory_policy.cache_history,
                planned_references=memory.planned,
                on_injected=recorder.observe_references
                if collecting and execution
                else None,
                summary=lambda count: recorder.summary(
                    count,
                    prompt,
                    memory,
                    allow_recent=allow_recent,
                ),
                budget=budget,
                events=events,
                on_delta=on_delta if binding.lesson_mode != "deferred" else None,
                on_tool_result=on_tool_result,
                policy=binding.policy,
                journal=journal,
                verification=recorder.verification,
                execution=execution,
            )
            result = with_learning_status(
                result, deferred=binding.lesson_mode == "deferred"
            )
            result = with_search_links(result)
            result = with_followup_status(result, session.db, workspace, events.turn_id)
            with trace.span("turn.commit"):
                # A tool attempt (including a refusal) owns its outcome. A
                # withdrawal never enables execution capture or LLM extraction.
                withdraw = len(result.messages) == 2 and withdrawal_allowed(
                    memory_policy, policy, prompt
                )
                exclusion = teaching.exclusion(
                    prompt,
                    result.messages,
                    requested=skill_policy.learning == "auto" and scope.active,
                )
                if exclusion:
                    collecting = queue_allowed(
                        memory_policy, skill_policy, policy, prompt, divided=True
                    )
                recorder.complete(
                    prompt,
                    result,
                    memory,
                    exclusion=exclusion,
                    enqueue_at=now() if collecting or withdraw else None,
                    raw_allowed=collecting
                    and memory_policy.can_index_questions(
                        policy.overrides if policy else {}
                    ),
                )
            completed = True
            total["committed"] = True
            if trace:
                total["answer_latency_ms"] = (perf_counter_ns() - start) / 1e6
        except KeyboardInterrupt, asyncio.CancelledError:
            events.emit("task.paused" if journal else "turn.cancelled")
            raise
        except Exception as exc:
            events.emit(
                "task.paused" if journal else "turn.failed", detail=type(exc).__name__
            )
            raise
        else:
            # The answer is durable. Deliver it once before optional learning
            # can suspend or be cancelled, without putting text in run_events.
            if on_answer is not None:
                on_answer(result.answer)
        finally:
            if completed or not journal:
                with trace.span("learning.after_turn", committed=completed) as learning:
                    await after_turn(
                        session.db,
                        home,
                        workspace,
                        events,
                        prompt,
                        observation_provider
                        if observation_provider is not None
                        else provider,
                        completed=completed,
                        memory=memory_policy,
                        skills=skill_policy,
                        tools=policy,
                        lesson_mode=binding.lesson_mode if completed else None,
                        scope=scope
                        if not completed or session.collection_allowed
                        else ObservationScope(),
                        budget=budget,
                        trace=trace,
                        diagnostics=learning,
                    )
        return result.answer
