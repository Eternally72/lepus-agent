"""Public command entry point and one-shot Agent invocation."""

from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from time import time

from lepus_agent.application.agent import run_agent
from lepus_agent.application.schedule_history import ScheduleRun, has_work
from lepus_agent.application.scheduling import run_due_schedules
from lepus_agent.config import Settings
from lepus_agent.events import RunEvent
from lepus_agent.provider.runtime import model_provider as openai_provider
from lepus_agent.provider.streaming import StreamSink
from lepus_agent.skills import assessments
from lepus_agent.skills.drafting import Material, model_draft
from lepus_agent.skills.edits import Suggestion, model_edit
from lepus_agent.skills.models import SkillDocument
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import ToolPolicy
from lepus_agent.tools.base import ToolResultSink


def _turn_options(
    settings: Settings, policy: ToolPolicy | None, detect_loops: bool
) -> dict:
    """Keep foreground and scheduled turns on the same host configuration."""
    if policy and not policy.search_url and settings.search_url:
        policy = replace(policy, search_url=settings.search_url)
    return {
        "home": settings.home,
        "workspace": Path.cwd(),
        "budget": settings.budget,
        "max_steps": settings.max_steps,
        "detect_loops": detect_loops,
        "policy": policy,
        "memory_policy": settings.memory,
        "skill_policy": settings.skills,
        "limits": settings.limits,
        "price": settings.price,
        "record_runs": settings.record_runs,
    }


async def ask(
    prompt: str,
    settings: Settings,
    *,
    session_id: str | None = None,
    policy: ToolPolicy | None = None,
    on_event: Callable[[RunEvent], None] | None = None,
    on_delta: StreamSink | None = None,
    on_tool_result: ToolResultSink | None = None,
    on_answer: Callable[[str], None] | None = None,
    resumable: bool = False,
    resume_number: int | None = None,
    detect_loops: bool = True,
) -> str:
    async with AsyncExitStack() as stack:
        provider = await stack.enter_async_context(openai_provider(settings))
        background = settings.for_background()
        observer = None
        if background is None:
            settings = replace(
                settings, skills=replace(settings.skills, observation_calls=0)
            )
        elif (
            background is not settings
            and settings.skills.observing
            and settings.skills.observation_calls
        ):
            observer = await stack.enter_async_context(openai_provider(background))
        return await run_agent(
            prompt,
            provider,
            **_turn_options(settings, policy, detect_loops),
            observation_provider=observer,
            session_id=session_id,
            select_session=True,
            on_event=on_event,
            on_delta=on_delta,
            on_tool_result=on_tool_result,
            on_answer=on_answer,
            resumable=resumable,
            resume_number=resume_number,
        )


async def scheduled_turns(
    settings_for_request: Callable[[], Settings],
    *,
    home: Path,
    workspace: Path,
    policy: ToolPolicy,
    detect_loops: bool,
    runtime_id: str | None = None,
) -> list[ScheduleRun]:
    """Deliver reminders even when background models are disabled or unavailable."""
    local = await run_due_schedules(
        home=home, workspace=workspace, policy=policy, runtime_id=runtime_id
    )
    if not has_work(home, workspace, time(), mode="model"):
        return local
    settings = settings_for_request().for_background()
    if settings is None:
        raise ValueError("定时任务尚未执行。请通过 /model background 启用后台模型")
    if settings.home != home or workspace != Path.cwd():
        raise ValueError("项目或资料目录已变化")
    async with openai_provider(settings) as provider:
        runs = await run_due_schedules(
            provider,
            runtime_id=runtime_id,
            include_local=False,
            **_turn_options(settings, policy, detect_loops),
        )
    return local + runs


async def draft_from_model(
    material: Material, name: str | None, settings: Settings
) -> SkillDocument:
    async with openai_provider(settings) as provider:
        return await model_draft(material, name, provider, settings.budget)


async def edit_from_model(material: Material, settings: Settings) -> Suggestion:
    async with openai_provider(settings) as provider:
        return await model_edit(material, provider, settings.budget)


async def assess_from_model(
    number: int,
    path: str,
    settings: Settings,
    load_policy: Callable[[], SkillPolicy],
    progress: Callable[[str], None] | None,
) -> assessments.Report:
    async with openai_provider(settings) as provider:
        return await assessments.evaluate(
            settings.home,
            number,
            path,
            load_policy=load_policy,
            provider=provider,
            settings=settings,
            progress=progress,
        )


def main() -> int:
    from lepus_agent.lepus_cli.main import main as launch

    return launch()
