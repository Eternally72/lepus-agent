"""Bind memory tools and keep their receipts out of later model requests."""

import json
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from lepus_agent.memory.session_index import headings, outline, related
from lepus_agent.provider.base import AssistantMessage, Message

from .base import Permission, Tool, ToolCall, ToolDefinition, ToolResult

if TYPE_CHECKING:
    from lepus_agent.memory.engine import MemoryEngine
    from lepus_agent.memory.notes import MemoryStore


def chat_history(messages: Sequence[Message]) -> list[Message]:
    """Memory tool receipts are turn-scoped. Keep full pairs for other tools."""
    visible = []
    hidden = set()
    for message in messages:
        if isinstance(message, AssistantMessage):
            # Providers can reuse call ids in different replies.
            hidden = {
                c.id
                for c in message.tool_calls
                if c.name in {"memory_search", "memory", "memory_write"}
            }
            if hidden:
                kept = tuple(c for c in message.tool_calls if c.id not in hidden)
                if not kept:
                    continue
                message = replace(message, tool_calls=kept)
        elif isinstance(message, ToolResult) and message.tool_call_id in hidden:
            continue
        visible.append(message)
    return visible


def _edit_receipt(call: ToolCall) -> ToolCall:
    if call.name != "memory":
        return call
    try:
        args = json.loads(call.arguments)
    except ValueError, RecursionError:
        return replace(call, arguments="{}")
    if not isinstance(args, dict):
        return replace(call, arguments="{}")
    return replace(
        call,
        arguments=json.dumps({k: args[k] for k in ("target", "action") if k in args}),
    )


def after_note_edit(
    messages: Sequence[Message], expired: set[str]
) -> Sequence[Message]:
    """Do not resend an obsolete note as a lookup result or edit argument."""
    if not expired:
        return messages
    visible = []
    lookups = set()
    for message in messages:
        if (
            isinstance(message, ToolResult)
            and message.tool_call_id in lookups
            and message.content in expired
        ):
            message = replace(message, content="笔记已更新。")
        elif isinstance(message, AssistantMessage) and message.tool_calls:
            lookups = {c.id for c in message.tool_calls if c.name == "memory_search"}
            calls = tuple(_edit_receipt(c) for c in message.tool_calls)
            message = replace(message, tool_calls=calls)
        visible.append(message)
    return visible


def memory_tool(store: MemoryStore, engine: MemoryEngine | None = None) -> Tool:
    return Tool(
        ToolDefinition(
            name="memory",
            description="按要求改手写笔记。memory 存工作约定，user 存用户事实和偏好。",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["memory", "user"]},
                    "action": {"type": "string", "enum": ["add", "replace", "remove"]},
                    "content": {
                        "type": "string",
                        "description": "add 或 replace 的新条目全文",
                    },
                    "old_text": {
                        "type": "string",
                        "description": "replace 或 remove 的原条目全文",
                    },
                },
                "required": ["target", "action"],
                "additionalProperties": False,
            },
        ),
        engine.edit_note if engine else store.update,
        effect="write",
    )


def summary_tools(engine: MemoryEngine) -> list[Tool]:
    policy = engine.policy
    if policy.read == "off":
        return []

    def search(query: str) -> str:
        if not isinstance(query, str) or not 0 < len(query.strip()) <= 4000:
            raise ValueError("请提供有效检索词")
        db, workspace = engine.db, engine.workspace
        query = query.strip()
        with engine.trace.span("memory.search") as info:
            if query in ("USER.md", "MEMORY.md"):
                info["level"] = "fixed"
                target = "user" if query == "USER.md" else "memory"
                return engine.read_note(target) or "暂无内容"
            if query == "index":
                info["level"] = "index"
                items = headings(db, workspace, profiles=policy.profiles)
                engine.track_search(items)
                return outline(items, profiles=policy.profiles) or "暂无会话索引"
            items = related(
                db, workspace, query, limit=min(5, policy.retrieval.max_sources)
            )
            engine.track_search(items)
            info.update(level="summary", count=len(items))
            return "\n\n".join(s.render() for s in items) or "没有匹配的会话摘要"

    return [
        Tool(
            ToolDefinition(
                "memory_search",
                "按关键词或 #编号查会话摘要。index 查长期索引，USER.md 和 MEMORY.md 查手写笔记。不能读取原始对话。",
                {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            search,
            Permission.ASK if policy.read == "manual" else Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        )
    ]
