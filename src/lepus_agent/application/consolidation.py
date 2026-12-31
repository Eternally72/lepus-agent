"""One bounded, leased session job. No SQLite transaction across provider awaits."""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.memory import digest, inbox, session_index
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.store import Clock, system_time
from lepus_agent.observability.history import recording
from lepus_agent.observability.limits import TokenLimits, TokenMeter
from lepus_agent.observability.pricing import ModelPrice
from lepus_agent.observability.scope import scope_key
from lepus_agent.provider.base import (
    ModelProvider,
    ProviderTimeout,
    TextMessage,
    economy_request,
    response_schema,
)
from lepus_agent.provider.observed import LimitedProvider, observed
from lepus_agent.tracing import Observer, Trace

from .migrations import open_state


async def consolidate_memory(
    provider: ModelProvider | None,
    *,
    home: Path,
    workspace: Path,
    policy: MemoryPolicy,
    now: Clock = system_time,
    budget: ContextBudget = DEFAULT_BUDGET,
    limits: TokenLimits | None = None,
    on_trace: Observer | None = None,
    record_runs: bool = False,
    price: ModelPrice | None = None,
    permissions: Mapping[str, str] | None = None,
    stats: dict[str, int] | None = None,
    min_age: float = 0,
) -> int:
    """Roll one authorized session forward. Never consult the original history index."""
    if stats is not None:
        stats.update(saved=0)
    if (
        provider is None
        or not policy.collects_sessions
        or not policy.can_extract(permissions or {})
    ):
        return 0
    home = home.absolute()
    workspace = workspace.resolve()
    cfg = policy.extraction
    lease = uuid4().hex
    with open_state(home) as db:
        prior = None

        def reserve_previous(sid: str) -> int:
            nonlocal prior
            prior = session_index.current(db, str(workspace), sid)
            return len(digest.request(prior, []).encode())

        turns = inbox.claim(
            db,
            str(workspace),
            now(),
            lease,
            cfg.timeout,
            min(
                24000,
                budget.window - budget.output - len(digest.INSTRUCTION.encode()) - 128,
            ),
            min_age=min_age,
            reserve=reserve_previous,
        )
        if not turns:
            return 0
        try:
            sid = turns[0].source.session_id
            if record_runs:
                on_trace = recording(home, workspace, sid, on_trace, price)
            trace = Trace(on_trace, lease)
            if limits:
                meter = TokenMeter(
                    limits, budget, trace, db, scope_key(str(workspace)), scope_key(sid)
                )
                provider = LimitedProvider(provider, meter.reserve)
            messages = [
                TextMessage("system", digest.INSTRUCTION),
                TextMessage("user", digest.request(prior, turns)),
            ]
            if budget.input_size(messages, ()) > budget.window - budget.output:
                raise ValueError("记忆整理超出请求窗口")
            with (
                trace.span("agent.total", committed=False) as total,
                trace.span("memory.extraction") as info,
            ):
                with (
                    economy_request.set(cfg.economy),
                    response_schema.set(digest.schema(cfg.format)),
                ):
                    async with asyncio.timeout(cfg.timeout):
                        reply = await observed(
                            provider, trace, "memory_extraction"
                        ).complete(messages, tools=())
                if (
                    reply.tool_calls
                    or not reply.content
                    or len(reply.content) > cfg.max_chars
                ):
                    raise ValueError("记忆整理需要有效的纯文本响应")
                draft = digest.parse(reply.content, turns)
                saved = digest.publish(db, lease, turns, prior, draft)
                if saved and prior:
                    db.finish_forget()
                info.update(
                    strategy="summaries",
                    outcome="saved" if saved else "empty",
                    count=saved,
                    saved=saved,
                )
                total["committed"] = True
                if stats is not None:
                    stats["saved"] = saved
                return saved
        except BaseException as exc:
            inbox.release(
                db,
                lease,
                now(),
                shrink=isinstance(exc, (TimeoutError, ProviderTimeout, ValueError)),
            )
            raise
