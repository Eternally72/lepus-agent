"""Revalidate cached reads without retrying external requests or mutations."""

import inspect
import json

from .base import Permission, Tool, ToolCall, ToolExecutionError
from .permissions import ToolPolicy

_LOCAL_VIEWS = {
    "read_file",
    "list_files",
    "search_files",
    "search_text",
    "git_status",
    "git_diff",
    "workflow_run",
}


async def verify_read(
    tool: Tool, policy: ToolPolicy, call: ToolCall, saved: str
) -> None:
    if tool.effect != "read":
        return
    if policy.permission_for(tool) == Permission.ASK and (
        policy.confirm is None or not await policy.confirm(tool.for_approval(call))
    ):
        raise ValueError("没有获得重新核对读取结果的权限")
    args = json.loads(call.arguments)
    if call.name in _LOCAL_VIEWS:
        source = "工作区"
    elif call.name == "memory_search" and args.get("query") in ("USER.md", "MEMORY.md"):
        source = "固定记忆"
    elif (
        call.name == "memory_search"
        and "history" not in tool.definition.parameters["properties"]
    ):
        source = "会话索引"
    else:
        return
    try:
        current = tool.handler(**args)
        if inspect.isawaitable(current):
            current = await current
    except ToolExecutionError, ValueError, TypeError, OSError:
        raise ValueError(f"无法核对{source}内容，任务未恢复") from None
    if current != saved:
        raise ValueError(f"{source}内容已变化，不能继续原任务")
