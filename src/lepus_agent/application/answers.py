"""Expose actual search destinations even if the response omits its links."""

from dataclasses import replace

from lepus_agent.core.loop import TurnResult
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.shared.links import destinations
from lepus_agent.tools import ToolResult
from lepus_agent.tools.search import RESULT_LINK


def with_search_links(result: TurnResult) -> TurnResult:
    searches: set[str] = set()
    links: dict[str, None] = {}
    for message in result.messages:
        if isinstance(message, AssistantMessage):
            searches = {c.id for c in message.tool_calls if c.name == "web_search"}
        elif isinstance(message, ToolResult) and message.tool_call_id in searches:
            for match in RESULT_LINK.finditer(message.content):
                links[match[1]] = None

    final = result.messages[-1]
    if (
        not links
        or not isinstance(final, AssistantMessage)
        or any(url in links for url in destinations(result.answer))
    ):
        return result
    # These are results, not a claim that the model verified or cited the pages.
    suffix = "\n".join(f"- <{url}>" for url in list(links)[:3])
    answer = f"{result.answer}\n\n搜索链接\n\n{suffix}"
    return replace(
        result,
        answer=answer,
        messages=(
            *result.messages[:-1],
            replace(final, content=answer, reasoning_content=None),
        ),
    )
