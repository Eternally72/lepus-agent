"""Shared, tool-free model boundary for post-turn learning."""

import asyncio
import sqlite3

from lepus_agent.provider.base import ModelProvider, TextMessage

from .sources import UserSource


async def analyze(
    db: sqlite3.Connection,
    provider: ModelProvider,
    source: UserSource,
    instruction: str,
    *,
    timeout: int,
    max_chars: int,
) -> str:
    """No assistant text, history, retrieval, tools or active write transaction."""
    if db.in_transaction or not source.current(db):
        raise ValueError("学习来源已变化或当前事务未结束")
    async with asyncio.timeout(timeout):
        reply = await provider.complete(
            [TextMessage("system", instruction), TextMessage("user", source.text)],
            tools=(),
        )
    if reply.tool_calls or not reply.content or len(reply.content) > max_chars:
        raise ValueError("学习请求需要长度受限的纯文本回答")
    return reply.content
