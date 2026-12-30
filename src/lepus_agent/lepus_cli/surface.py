"""Keep committed replies and tool outcomes in native scrollback."""

import asyncio

from rich.console import Console, RenderableType
from rich.control import Control
from rich.padding import Padding
from rich.segment import ControlType
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from lepus_agent.commands.presentation import one_line, waiting_label
from lepus_agent.commands.receipts import Receipt, tool_activity, tool_receipt
from lepus_agent.commands.welcome import WelcomeCard
from lepus_agent.events import RunEvent
from lepus_agent.provider.streaming import StreamDelta
from lepus_agent.terminal import Conversation, render_answer
from lepus_agent.tools import ToolCall, ToolResult

from .streaming import Preview


def terminal_console() -> Console:
    return Console(
        highlight=False,
        theme=Theme(
            {
                "markdown.code": "bold",
                "markdown.link": "underline",
                "markdown.link_url": "underline",
                "markdown.h1": "bold",
                "markdown.h2": "bold",
                "markdown.h3": "bold",
                "markdown.block_quote": "dim",
                "markdown.item.number": "bold",
                "markdown.table.border": "dim",
                "markdown.table.header": "bold",
            }
        ),
    )


def show_welcome(chat: Conversation) -> None:
    banner = Console(stderr=True, highlight=False)
    if banner.is_dumb_terminal or banner.encoding != "utf-8":
        banner.print(Text(f"Lepus Agent  ·  {one_line(chat.model)}  ·  /help"))
        return
    if chat.history:
        title = Text.assemble((" ✦ Lepus Agent ", "bold"), ("  继续对话", "dim"))
        title.truncate(banner.width, overflow="ellipsis")
        banner.print(title)
        return
    card = WelcomeCard.current(chat)
    banner.print(Padding(card.render(banner.width - 2, max(1, banner.height - 6)), 1))


def show_approval(question: str, details: str) -> None:
    """Keep the exact requested target above the default-deny prompt."""
    console = Console(stderr=True, highlight=False)
    if not console.is_dumb_terminal and console.encoding == "utf-8":
        console.print(Text(" " + "─" * max(1, console.width - 2), "dim"))
    console.print(Padding(Text(question, "bold"), (0, 1)))
    console.print(Padding(Text(details), (0, 3)))
    console.print(Text("   仅本次允许 [y/N] "), end="")


def choose_session(chat: Conversation) -> None:
    sessions = chat.sessions()
    if not sessions:
        print("暂无已完成的会话")
        return
    for i, session in enumerate(sessions, 1):
        mark = "❯" if session.session_id == chat.session_id else " "
        print(f"{mark} {i}. {one_line(session.title)}  ·  {session.turns} 轮")
    try:
        choice = input("输入序号续聊，回车返回 › ").strip()
    except EOFError, KeyboardInterrupt:
        return
    if not choice:
        return
    if not choice.isdecimal() or not 1 <= int(choice) <= len(sessions):
        raise ValueError("请输入列表中的会话序号")
    chat.select(sessions[int(choice) - 1].session_id)
    show_welcome(chat)


class Transcript:
    def __init__(self, console: Console, chat: Conversation | None = None):
        self.console = console
        self.chat = chat
        self.pending: asyncio.TimerHandle | None = None
        self.outcome: RunEvent | None = None
        self.preview = Preview(console)
        self.shown_tools = False
        self.has_question = False

    def _row(self, marker: str, body: RenderableType, style: str = "") -> None:
        row = Table.grid(expand=True)
        row.add_column(width=2, no_wrap=True)
        row.add_column(ratio=1, overflow="fold")
        row.add_row(
            Text(f"{marker} ", "dim" if marker == "❯" else ""), body, style=style
        )
        self.console.print(Padding(row, (0, 1)))
        self.console.print()

    def question(self, prompt: str) -> None:
        if self.has_question:
            self.console.print()
        self.has_question = True
        self.shown_tools = False
        # Echo literal input after prompt_toolkit has cleared its transient UI.
        body = Text("".join(c for c in prompt if c.isprintable() or c in "\n\t"))
        style = ""
        if self.console.color_system in ("truecolor", "256"):
            style = "#fafafa on #303030"
        self._row("❯", body, style)

    def answer(self, text: str) -> None:
        self.clear()
        preview = (
            self.chat.receipts.get(len(self.chat.history) - 1) if self.chat else None
        )
        if preview and not self.shown_tools:
            self._row("●", preview.heading(self.console.width - 4, hint="Ctrl+O 展开"))
        elif self.shown_tools:
            self.console.print()
        self._row("●", render_answer(text))

    def delta(self, delta: StreamDelta) -> None:
        if self.pending:
            self.clear()
        self.preview.update(delta)

    def progress(self, event: RunEvent) -> None:
        activity = tool_activity(event)
        if event.kind in {"model.started", "tool.started"}:
            self.clear()
            label = "正在思考…" if event.kind == "model.started" else activity
            self._waiting(label, asyncio.get_running_loop().time())
        elif event.kind in {
            "tool.approval_requested",
            "turn.failed",
            "turn.cancelled",
            "task.paused",
        }:
            self.clear()
        elif activity:
            self.clear()
            self.outcome = event
            if event.kind == "tool.cancelled":
                self.clear()

    def _waiting(self, label: str, since: float) -> None:
        loop = asyncio.get_running_loop()
        elapsed = loop.time() - since
        if self.pending:
            self._erase()
        title = waiting_label(label, elapsed)
        line = Text(f" {title}    Ctrl+C 中断", "dim")
        line.truncate(max(1, self.console.width - 1), overflow="ellipsis")
        self.console.print(line, end="")
        self.pending = loop.call_later(
            0.125 if elapsed >= 1 else 1, self._waiting, label, since
        )

    def tool_result(self, step: int, call: ToolCall, result: ToolResult) -> None:
        if self.outcome and (self.outcome.step, self.outcome.tool_call_id) == (
            step,
            call.id,
        ):
            self._finish_tool(tool_receipt(call, result, self.outcome))

    def _finish_tool(self, receipt: Receipt) -> None:
        if self.outcome is None:
            return
        style = "dim" if self.outcome.kind == "tool.succeeded" else "bold"
        self.outcome = None
        line = Text.assemble((" ● ", style), receipt.heading(self.console.width - 4))
        self.console.print(line)
        self.shown_tools = True

    def clear(self) -> None:
        self.preview.clear()
        if self.outcome:
            self._finish_tool(Receipt(tool_activity(self.outcome), ""))
        if self.pending:
            self.pending.cancel()
            self.pending = None
            self._erase()

    def _erase(self) -> None:
        self.console.control(
            Control(ControlType.CARRIAGE_RETURN, (ControlType.ERASE_IN_LINE, 2))
        )
