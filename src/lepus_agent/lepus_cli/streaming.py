"""Bounded, transient previews for an interactive terminal's native scrollback."""

import asyncio
from time import monotonic

from rich.console import Console
from rich.live import Live
from rich.text import Text

from lepus_agent.commands.presentation import display_fragment, one_line, summary_text
from lepus_agent.provider.streaming import StreamDelta


class Preview:
    def __init__(self, console: Console):
        self.console = console
        self.live: Live | None = None
        self.kind = ""
        self.tail = ""
        self.next_frame = 0.0
        self.scheduled: asyncio.TimerHandle | None = None

    def update(self, delta: StreamDelta) -> None:
        if self.live is None or self.kind != delta.kind:
            self.clear()
            self.kind = delta.kind
            # Live retains the previous region's height even after stop().
            # Reusing it would erase completed tool rows above the new draft.
            self.live = Live(
                console=self.console,
                auto_refresh=False,
                transient=True,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            self.live.start()
        self.tail = (self.tail + display_fragment(delta.text))[-4096:]
        if self.scheduled is not None:
            return
        delay = self.next_frame - monotonic()
        if delay > 0:
            self.scheduled = asyncio.get_running_loop().call_later(delay, self._paint)
        else:
            self._paint()

    def _paint(self) -> None:
        self.scheduled = None
        if self.live is None:
            return
        self.next_frame = monotonic() + 1 / 30
        width = max(1, self.console.width - 4)
        height = 2 if self.kind == "summary" else 10
        height = min(height, max(1, self.console.height - 4))
        body = summary_text(self.tail) if self.kind == "summary" else self.tail
        text = Text(body + "▍", style="dim" if self.kind == "summary" else "")
        lines = text.wrap(self.console, width)[-height:]
        marker = " ✦ " if self.kind == "summary" else " ● "
        body = Text.assemble((marker, "bold"), Text("\n   ").join(lines))
        self.live.update(body, refresh=True)

    def clear(self) -> None:
        if self.scheduled is not None:
            self.scheduled.cancel()
            self.scheduled = None
        if self.live is None:
            return
        self.live.stop()
        self.live = None
        if self.kind == "summary":
            line = Text(" ✦ 思考摘要  " + one_line(summary_text(self.tail)), "dim")
            line.truncate(max(1, self.console.width - 1), overflow="ellipsis")
            self.console.print(line)
        self.kind = self.tail = ""
        self.next_frame = 0.0
