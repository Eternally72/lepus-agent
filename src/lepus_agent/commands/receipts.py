"""Bounded, plain-text previews of tools already recorded in a turn."""

import json
from collections.abc import Iterable
from dataclasses import dataclass

from rich.text import Text

from lepus_agent.events import RunEvent
from lepus_agent.provider.base import AssistantMessage, Message
from lepus_agent.tools import ToolCall, ToolResult

from .presentation import one_line

_OUTCOME = {
    "tool.denied": "已拒绝",
    "tool.failed": "执行失败",
    "tool.cancelled": "已取消",
    "tool.succeeded": "已完成",
}


@dataclass(frozen=True)
class Receipt:
    title: str
    result: str

    def heading(self, width: int, *, expanded: bool, tui: bool) -> Text:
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
        if gap < 1:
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


def receipt(
    messages: Iterable[Message], events: Iterable[RunEvent] = ()
) -> Receipt | None:
    calls: dict[str, ToolCall] = {}
    # A replay has no live outcomes. Never infer success from a tool's output text.
    outcomes = iter(
        (e.tool_call_id, _OUTCOME[e.kind]) for e in events if e.kind in _OUTCOME
    )
    entries = []
    for message in messages:
        if isinstance(message, AssistantMessage):
            calls = {call.id: call for call in message.tool_calls}
        elif isinstance(message, ToolResult) and message.tool_call_id in calls:
            call = calls[message.tool_call_id]
            call_id, state = next(outcomes, (None, ""))
            state = state if call_id == call.id else ""
            path = _file(call)
            if path:
                label = "已读 1 个文件" if state == "已完成" else state or "读取文件"
                title = label + "  " + one_line(path)
            else:
                title = "  ".join(filter(None, (one_line(call.name), state)))
            entries.append((title, path, message.content, state))

    if not entries:
        return None
    if len(entries) == 1:
        title, path, content, _ = entries[0]
        return Receipt(title, "\n".join(_excerpt(content, path, 6)))
    failures = sum(bool(state and state != "已完成") for *_, state in entries)
    label = f"{len(entries)} 次工具调用"
    if failures:
        label += f"  ·  {failures} 次未完成"
    rows = []
    for title, path, content, _ in entries[:3]:
        rows.append(title)
        rows.extend(_excerpt(content, path, 1))
    if len(entries) > 3:
        rows.append(f"… 另有 {len(entries) - 3} 次调用")
    return Receipt(label, "\n".join(rows))
