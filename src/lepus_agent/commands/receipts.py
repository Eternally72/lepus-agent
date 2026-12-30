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
    tool: str = ""

    def heading(self, width: int, *, expanded: bool, tui: bool) -> Text:
        hint = ""
        if tui:
            # Every row is clickable. Only the most recent one responds to
            # Ctrl+O, so don't put a misleading shortcut on each old row.
            if self.tool in _ACTIONS and width >= 60:
                hint = self.tool
        elif self.result:
            hint = "Ctrl+O " + ("收起" if expanded else "展开")
            if width < 40:
                hint = "Ctrl+O" if width >= 32 else "^O"
        title = Text(self.title)
        room = width - 2 - Text(hint).cell_len
        title.truncate(max(1, room - 1), overflow="ellipsis")
        first, _, _ = title.plain.partition("  ")
        title.stylize("bold", 0, len(first))
        title.stylize("dim", len(first))
        gap = room - title.cell_len
        if not hint or gap < 1:
            return title
        return Text.assemble(title, " " * (gap if tui else min(gap, 3)), (hint, "dim"))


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
    if path:
        label = "已读 1 个文件" if state == "已完成" else state or "读取文件"
        title = label + "  " + one_line(path)
    else:
        title = _title(call.name, state)
    content = result.content
    if call.name == "web_search" and content.startswith(SEARCH_NOTICE):
        content = content.removeprefix(SEARCH_NOTICE)
        title += f" · {len(RESULT_LINK.findall(content))} 条结果"
    if call.name == "web_fetch" and content.startswith(PAGE_NOTICE):
        target, _, content = content.removeprefix(PAGE_NOTICE).partition("\n")
        try:
            host = urlsplit(target).hostname
        except ValueError:
            host = None
        if host:
            title += " · " + one_line(host)
    return Receipt(title, "\n".join(_excerpt(content, path, 6)), tool=call.name)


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
