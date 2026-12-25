"""Explicit terminal shortcuts use the same permissions and tools as model calls."""

import json
from collections.abc import Awaitable, Callable, Mapping

from lepus_agent.config import environment
from lepus_agent.tools import (
    Permission,
    ToolCall,
    ToolPolicy,
    ToolRegistry,
    execute_tool,
)
from lepus_agent.tools.search import terminal_search_url
from lepus_agent.tools.web import web_tools


async def everyday(
    line: str,
    grants: Mapping[str, Permission],
    confirm: Callable[[ToolCall], Awaitable[bool]],
) -> str:
    command, *rest = line.split(maxsplit=1)
    argument = rest[0].strip() if rest else ""
    endpoint = terminal_search_url(environment())
    policy = ToolPolicy(grants, confirm, search_url=endpoint)
    if command == "/search" and argument:
        name, arguments = "web_search", {"query": argument}
        tools = web_tools(endpoint)
    else:
        raise ValueError("用法 /search 关键词")
    if policy.optional_permission(name) == Permission.DENY:
        return f"权限拒绝：{name} 未启用"
    call = ToolCall("local", name, json.dumps(arguments, ensure_ascii=False))
    result = await execute_tool(call, ToolRegistry(tools), policy=policy)
    return result.content
