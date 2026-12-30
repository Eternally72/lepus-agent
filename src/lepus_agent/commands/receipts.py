"""Bounded, plain-text previews of tools already recorded in a turn."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from rich.text import Text

from lepus_agent.events import RunEvent
from lepus_agent.provider.base import AssistantMessage, Message
from lepus_agent.tools import ToolCall, ToolResult
from lepus_agent.tools.search import RESULT_LINK
from lepus_agent.tools.web import PAGE_NOTICE, SEARCH_NOTICE

from .presentation import one_line

_OUTCOME = {
    "tool.denied": "已拒绝",
    "tool.failed": "执行失败",
    "tool.cancelled": "已取消",
    "tool.succeeded": "已完成",
}
_STATES = _OUTCOME | {"tool.approval_requested": "等待确认", "tool.started": "执行中"}
_ACTIONS = {
    "web_search": "搜索网页",
    "web_fetch": "读取网页",
    "read_file": "读取文件",
    "list_files": "列出文件",
    "search_files": "搜索文件",
    "search_text": "搜索文本",
    "write_file": "写入文件",
    "edit_file": "编辑文件",
    "current_time": "查询时间",
}


def _title(name: str, state: str) -> str:
    return "  ".join(filter(None, (_ACTIONS.get(name) or one_line(name)[:80], state)))


def tool_activity(event: RunEvent) -> str:
    if event.tool_name and event.kind in _STATES:
        return _title(event.tool_name, _STATES[event.kind])
    return ""


@dataclass(frozen=True)
class Receipt:
    title: str
    result: str
    # The CLI can fold the batch. The full-screen transcript keeps one row
    # per invocation in the order the executor actually returned the results.
    parts: tuple[Receipt, ...] = ()

    def heading(self, width: int, *, hint: str = "") -> Text:
        """Keep the action and its outcome together, including on narrow screens."""
        action, _, detail = self.title.partition("  ")
        title = Text(action, "bold")
        if detail:
            title.append("  " + detail, "not bold dim")
        tail = Text("  " + hint, "dim") if hint and self.result else Text()
        if tail.cell_len + 10 > width:
            tail = Text()
        title.truncate(max(1, width - tail.cell_len), overflow="ellipsis")
        return Text.assemble(title, tail)


def _file(call: ToolCall) -> str:
    if call.name == "read_file":
        try:
            args = json.loads(call.arguments)
        except ValueError, RecursionError:
            return ""
        if isinstance(args, dict) and isinstance(args.get("path"), str):
            return args["path"]
    return ""


def _excerpt(content: str, path: str, limit: int) -> list[str]:
    rows = []
    for raw in content.split("\n", limit)[:limit]:
        line = one_line(raw[:400])
        if path and raw.startswith(path + ":"):
            number, sep, source = raw[len(path) + 1 :].partition(":")
            if sep and number.isdecimal():
                line = f"{number:>3} │ " + one_line(source[:400])
        value = Text(line)
        value.truncate(100, overflow="ellipsis")
        rows.append(value.plain)
    if (extra := content.count("\n") + 1 - limit) > 0:
        rows.append(f"… 另有 {extra} 行")
    return rows


def tool_receipt(call: ToolCall, result: ToolResult, event: RunEvent | None) -> Receipt:
    """Render a completed tool consistently during a turn and on replay."""
    state = (
        _OUTCOME.get(event.kind, "") if event and event.tool_call_id == call.id else ""
    )
    path = _file(call)
    detail = one_line(path)
    content = result.content
    if call.name == "web_search" and content.startswith(SEARCH_NOTICE):
        content = content.removeprefix(SEARCH_NOTICE)
        detail = f"{len(RESULT_LINK.findall(content))} 条结果"
    if call.name == "web_fetch" and content.startswith(PAGE_NOTICE):
        target, _, content = content.removeprefix(PAGE_NOTICE).partition("\n")
        try:
            host = urlsplit(target).hostname
        except ValueError:
            host = None
        if host:
            detail = one_line(host)
    if not detail:
        detail = state
    elif state and state != "已完成":
        detail = f"{state} · {detail}"
    title = _title(call.name, detail)
    return Receipt(title, "\n".join(_excerpt(content, path, 6)))


def receipt(
    messages: Iterable[Message], events: Iterable[RunEvent] = ()
) -> Receipt | None:
    calls: dict[str, ToolCall] = {}
    # A replay has no live outcomes. Never infer success from a tool's output text.
    outcomes = (e for e in events if e.kind in _OUTCOME)
    failures = 0
    entries = []
    for message in messages:
        if isinstance(message, AssistantMessage):
            calls = {call.id: call for call in message.tool_calls}
        elif isinstance(message, ToolResult) and message.tool_call_id in calls:
            call = calls[message.tool_call_id]
            event = next(outcomes, None)
            if (
                event
                and event.tool_call_id == call.id
                and event.kind != "tool.succeeded"
            ):
                failures += 1
            entries.append(tool_receipt(call, message, event))

    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    label = f"{len(entries)} 次工具调用"
    if failures:
        label += f"  ·  {failures} 次未完成"
    rows = []
    for part in entries[:3]:
        rows.append(part.title)
        rows.append(part.result.partition("\n")[0])
    if len(entries) > 3:
        rows.append(f"… 另有 {len(entries) - 3} 次调用")
    return Receipt(label, "\n".join(rows), tuple(entries))
