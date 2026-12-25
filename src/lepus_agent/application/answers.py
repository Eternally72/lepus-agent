"""Expose actual search destinations even if the response omits its links."""

from dataclasses import replace

from lepus_agent.core.loop import TurnResult
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.tools import ToolResult


def with_search_links(result: TurnResult) -> TurnResult:
    searches: set[str] = set()
    links = []
    for message in result.messages:
        if isinstance(message, AssistantMessage):
            searches = {c.id for c in message.tool_calls if c.name == "web_search"}
        elif isinstance(message, ToolResult) and message.tool_call_id in searches:
            for line in message.content.splitlines():
                if line.startswith("链接 https://"):
                    link = line.removeprefix("链接 ")
                    if link in result.answer:
                        return result
                    if link not in links:
                        links.append(link)

    final = result.messages[-1]
    if not links or not isinstance(final, AssistantMessage):
        return result
    # These are results, not a claim that the model verified or cited the pages.
    suffix = "\n".join(f"- <{url}>" for url in links[:3])
    answer = f"{result.answer}\n\n搜索链接\n\n{suffix}"
    return replace(
        result,
        answer=answer,
        messages=(
            *result.messages[:-1],
            replace(final, content=answer, reasoning_content=None),
        ),
    )
