"""One bounded, leased session job. No SQLite transaction across provider awaits."""

import asyncio
import json
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path
from uuid import uuid4

from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.core.loop import run_turn
from lepus_agent.memory import (
    behavior,
    digest,
    inbox,
    retention,
    semantic,
    session_index,
)
from lepus_agent.memory.cards import (
    INSTRUCTION,
    output_schema,
    parse_cards,
    with_execution,
)
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.store import AtomicStore, Clock, system_time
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
from lepus_agent.tools.memory_agent import ROLE, Organizer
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
    note_turn_ids: AbstractSet[str] = frozenset(),
) -> int:
    """Update one session. The archive is never an input to a consolidation job."""
    if not isinstance(note_turn_ids, AbstractSet) or not all(
        isinstance(key, str) and key for key in note_turn_ids
    ):
        raise ValueError("原文笔记需提供发言 ID 集合")
    note_turn_ids = frozenset(note_turn_ids)
    if policy.summaries and note_turn_ids:
        raise ValueError("会话摘要不接受原文笔记，请使用显式历史搜索")
    if stats is not None:
        stats.update(saved=0, pending=0)
    if not policy.collects_sessions or not policy.can_extract(permissions or {}):
        return 0
    home = home.absolute()
    workspace = workspace.resolve()
    cfg = policy.extraction
    instruction = (
        digest.INSTRUCTION
        if policy.summaries
        else (
            INSTRUCTION
            + f"\n按最后一条来源归属，每条新发言最多 {cfg.max_candidates} 个情境。"
        )
    )
    can_read = (
        policy.read == "auto"
        and (permissions or {}).get("memory_search", "allow") == "allow"
    )
    agent = (
        not policy.summaries
        and policy.write == "auto"
        and can_read
        and cfg.format == "text"
        and budget.window - budget.output > 15000
    )
    patterns = (
        not policy.summaries and policy.write == "auto" and can_read and policy.profiles
    )
    if patterns:
        instruction += behavior.INSTRUCTION
    if agent:
        instruction += ROLE
    lease = uuid4().hex
    with open_state(home) as db:
        if (
            not policy.summaries
            and policy.write == "auto"
            and policy.lifecycle
            and can_read
        ):
            count = retention.archive_idle(db, workspace, now())
            if count and stats is not None:
                stats["archived"] = count
        prior = None

        def reserve_previous(sid: str) -> int:
            nonlocal prior
            prior = session_index.current(db, str(workspace), sid)
            return len(digest.request(prior, []).encode())

        # The previous revision and lease are selected in the same transaction.
        turns = (
            []
            if provider is None
            else inbox.claim(
                db,
                str(workspace),
                now(),
                lease,
                cfg.timeout,
                min(
                    24000,
                    budget.window
                    - budget.output
                    - len(instruction.encode())
                    - (7500 if agent else 128),
                ),
                include_prior=can_read and not policy.summaries,
                min_age=min_age,
                summaries=policy.summaries,
                reserve=reserve_previous if policy.summaries else None,
            )
        )
        if not turns:
            if can_read and not policy.summaries:
                await semantic.build(
                    AtomicStore(db, workspace, lease, now=now), home, policy
                )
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
            organizer = (
                Organizer(AtomicStore(db, workspace, lease, now=now), turns)
                if agent
                else None
            )
            if policy.summaries:
                data = digest.request(prior, turns)
                schema = digest.schema(cfg.format)
            else:
                data = (
                    organizer.data()
                    if organizer
                    else json.dumps(
                        [t.render(i) for i, t in enumerate(turns, 1)],
                        ensure_ascii=False,
                    )
                )
                schema = output_schema(cfg.format, patterns=patterns)
            with (
                trace.span("agent.total", committed=False) as total,
                trace.span("memory.extraction") as info,
            ):
                with (
                    economy_request.set(cfg.economy),
                    response_schema.set(schema),
                ):
                    async with asyncio.timeout(cfg.timeout):
                        if organizer:
                            result = await run_turn(
                                data,
                                provider,
                                system_prompt=instruction,
                                tools=organizer.tools(),
                                on_trace=trace,
                                purpose="memory_extraction",
                                budget=budget,
                                max_steps=3,
                            )
                            content = result.answer
                        else:
                            messages = [
                                TextMessage("system", instruction),
                                TextMessage("user", data),
                            ]
                            if (
                                budget.input_size(messages, ())
                                > budget.window - budget.output
                            ):
                                raise ValueError("记忆整理超出请求窗口")
                            reply = await observed(
                                provider, trace, "memory_extraction"
                            ).complete(messages, tools=())
                            content = None if reply.tool_calls else reply.content
                if not content or len(content) > cfg.max_chars:
                    raise ValueError("记忆整理需要有效的纯文本响应")
                if policy.summaries:
                    draft = digest.parse(content, turns)
                    saved = digest.publish(db, lease, turns, prior, draft)
                    info.update(
                        strategy="summaries",
                        outcome="saved" if saved else "empty",
                        count=saved,
                        saved=saved,
                        pending=0,
                    )
                    total["committed"] = True
                    if stats is not None:
                        stats["saved"] = saved
                    return saved
                decisions = inbox.Decisions(turns)
                drafts = parse_cards(
                    content,
                    turns,
                    cfg.max_candidates,
                    extra=organizer.turns if organizer else None,
                    decisions=decisions,
                )
                if policy.write == "auto":
                    drafts = with_execution(
                        drafts,
                        turns,
                        organizer.statuses if organizer else {},
                        decisions,
                    )
                saved, pending = inbox.complete(
                    db,
                    lease,
                    turns,
                    drafts,
                    now(),
                    policy=policy,
                    decisions=decisions,
                    patterns=patterns,
                    allow_raw=policy.can_index_questions(permissions or {}),
                    note_turn_ids=note_turn_ids,
                )
                info["decisions"] = decisions.finish()
                indexed = sum(r["reason"] == "raw_index" for r in decisions.rows)
                if stats is not None:
                    stats.update(saved=saved, pending=pending)
                    if indexed:
                        stats["raw_indexed"] = indexed
                n = saved + pending
                info.update(
                    outcome="saved"
                    if saved
                    else "pending"
                    if pending
                    else "indexed"
                    if indexed
                    else "empty",
                    count=n,
                    saved=saved,
                    pending=pending,
                )
                total["committed"] = True
                if can_read and (saved or indexed):
                    await semantic.build(
                        AtomicStore(db, workspace, lease, now=now),
                        home,
                        policy,
                        limit=32,
                    )
                return n
        except BaseException as exc:
            inbox.release(
                db,
                lease,
                now(),
                shrink=isinstance(exc, (TimeoutError, ProviderTimeout))
                or (policy.write == "auto" and isinstance(exc, ValueError)),
            )
            raise
