"""Write finished turns to native scrollback. Redraw only the pending line."""

from rich.console import Console, RenderableType
from rich.control import Control
from rich.segment import ControlType
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from lepus_agent.commands.presentation import one_line
from lepus_agent.commands.welcome import WelcomeCard
from lepus_agent.events import RunEvent
from lepus_agent.terminal import Conversation, describe_event, render_answer


def terminal_console() -> Console:
    return Console(
        highlight=False,
        theme=Theme(
            {
                "markdown.code": "bold",
                "markdown.link": "underline",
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


def show_welcome(chat: Conversation, *, editable: bool) -> None:
    banner = Console(stderr=True, highlight=False)
    if chat.history:
        title = Text(one_line(chat.history[0][1]))
        title.truncate(max(1, banner.width - 16), overflow="ellipsis")
        banner.print(Text.assemble((" ✦ Lepus ", "bold"), ("  续聊  ", "dim"), title))
    elif banner.is_dumb_terminal or banner.encoding != "utf-8":
        banner.print(Text(f"Lepus Agent  ·  {one_line(chat.model)}  ·  /help"))
    elif not editable:
        card = WelcomeCard.load(chat.home, chat.model)
        banner.print(card.render(banner.width, banner.height - 4, tui=False))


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
    show_welcome(chat, editable=True)


class Transcript:
    def __init__(self, console: Console, chat: Conversation):
        self.console = console
        self.chat = chat
        self.pending = False

    def _row(self, marker: str, body: RenderableType, style: str = "") -> None:
        row = Table.grid(expand=True)
        row.add_column(width=3, no_wrap=True)
        row.add_column(ratio=1, overflow="fold")
        row.add_row(Text(f" {marker} ", "bold"), body, style=style)
        self.console.print(row)
        self.console.print()

    def question(self, prompt: str) -> None:
        # Echo literal input after prompt_toolkit has cleared its transient UI.
        body = Text("".join(c for c in prompt if c.isprintable() or c in "\n\t"))
        style = "bold"
        if self.console.color_system in ("truecolor", "256"):
            style += " #fafafa on #2a2a2a"
        self._row("❯", body, style)

    def answer(self, text: str) -> None:
        self.clear()
        preview = self.chat.receipts.get(len(self.chat.history) - 1)
        if preview:
            self._row(
                "●", preview.heading(self.console.width - 3, expanded=False, tui=False)
            )
        self._row("●", render_answer(text))

    def progress(self, event: RunEvent) -> None:
        if event.kind in {"model.started", "tool.started"}:
            self.clear()
            label = (
                "正在思考…"
                if event.kind == "model.started"
                else one_line(describe_event(event))
            )
            line = Text(f" ✦ {label}    Ctrl+C 中断", "dim")
            line.truncate(max(1, self.console.width - 1), overflow="ellipsis")
            self.console.print(line, end="")
            self.pending = True
        elif event.kind in {"tool.approval_requested", "turn.failed", "turn.cancelled"}:
            self.clear()

    def clear(self) -> None:
        if self.pending:
            self.console.control(
                Control(ControlType.CARRIAGE_RETURN, (ControlType.ERASE_IN_LINE, 2))
            )
            self.pending = False
