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
from lepus_agent.tools.builtins import everyday_tools
from lepus_agent.tools.desktop import APPS
from lepus_agent.tools.search import terminal_search_url
from lepus_agent.tools.web import SEARCH_NOTICE, link_url


async def everyday(
    line: str,
    grants: Mapping[str, Permission],
    confirm: Callable[[ToolCall], Awaitable[bool]],
) -> str:
    command, *rest = line.split(maxsplit=1)
    argument = rest[0].strip() if rest else ""
    endpoint = terminal_search_url(environment())
    policy = ToolPolicy(grants, confirm, search_url=endpoint)
    tools = ToolRegistry(everyday_tools(endpoint))
    if command == "/search" and argument:
        name, arguments = "web_search", {"query": argument}
    elif command == "/open":
        if tools.get("open_app") is None:
            return "需要 Windows 或启用 Windows 互操作的 WSL"
        if argument.lower().startswith("https://"):
            try:
                destination = link_url(argument)
            except ValueError as exc:
                return str(exc)
            name, arguments = "open_url", {"url": destination}
        else:
            names = {label.casefold(): key for key, label in APPS.items()}
            names.update(
                {"设置": "settings", "浏览器": "browser", "资源管理器": "explorer"}
            )
            app = names.get(argument.casefold(), argument.casefold())
            if app not in APPS:
                return "用法 /open 应用名 或 /open https://…\n" + "\n".join(
                    f"{key}  {label}" for key, label in APPS.items()
                )
            name, arguments = "open_app", {"app": app}
    else:
        raise ValueError("用法 /search 关键词")
    if policy.optional_permission(name) == Permission.DENY:
        return f"权限拒绝：{name} 未启用"
    call = ToolCall("local", name, json.dumps(arguments, ensure_ascii=False))
    result = await execute_tool(call, tools, policy=policy)
    return result.content.removeprefix(SEARCH_NOTICE)
