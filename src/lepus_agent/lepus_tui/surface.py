"""Welcome artwork and the message composer. Motion never edits the document."""

from time import monotonic

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.color import Color
from textual.containers import Horizontal
from textual.geometry import Region
from textual.message import Message
from textual.strip import Strip
from textual.widgets import Button, Static, TextArea

from lepus_agent.commands.completion import Menu
from lepus_agent.commands.presentation import input_history, waiting_label
from lepus_agent.commands.receipts import Receipt
from lepus_agent.commands.welcome import WelcomeCard

from .completion import Suggestions


class HintBar(Horizontal):
    """Fit complete shortcuts into a single row. Only the model may be abbreviated."""

    def on_resize(self) -> None:
        self.set_class(self.size.width < 36, "minimal")
        self.fit()

    def fit(self) -> None:
        if not self.is_mounted or not self.size.width:
            return
        reading = self.has_class("reading")
        working = self.has_class("working")
        # Textual keeps at least one cell for the flexible session caption.
        room = self.size.width - (3 if reading else 1)

        def place(name: str, show: bool = True, *, reserve: int = 0) -> None:
            nonlocal room
            item = self.get_child_by_id(name)
            width = (
                item.get_content_width(self.size, self.app.size)
                + item.styles.margin.width
            )
            item.display = show and width + reserve <= room
            if item.display:
                room -= width

        place("keys")
        place("latest", reading)
        place("inbox", self.has_class("unread") and not working)
        place("review-count", self.has_class("pending") and not working)
        idle = not working and not reading
        place("plan-usage", idle and self.has_class("plan"))
        place("theme", idle)
        place("slash", not working)
        # Save enough space for the model switcher on ordinary terminals.
        model = self.get_child_by_id("current-model", Button)
        model.display = idle and not self.has_class("hide-model") and room >= 14
        place("sessions", idle, reserve=14 if model.display else 0)
        if model.display:
            model.styles.max_width = room


class Welcome(Static):
    """Only the star in the mark changes. Keep workspace text literal."""

    phase = 0
    _trail = "✦✧·✧"

    def __init__(self, card: WelcomeCard) -> None:
        super().__init__(id="welcome", markup=False)
        self.card = card

    def on_resize(self, event: events.Resize) -> None:
        self.paint()

    def paint(self) -> None:
        self.update(
            self.card.render(*self.size, star=self._trail[self.phase]), layout=False
        )

    def advance(self) -> None:
        if self.size.width >= 36:
            self.phase = (self.phase + 1) % len(self._trail)
            self.paint()


class ToolLine(Static):
    """One compact row in its original turn, with a local, opt-in excerpt."""

    def __init__(self, receipt: Receipt, *, saved: bool = True):
        super().__init__(classes="receipt", markup=False)
        self.receipt = receipt
        self.saved = saved
        self.expanded = False
        self.tooltip = "点击查看本条摘录 · Ctrl+O 最近一条 · 回答后按 Ctrl+T 查看记录"

    def on_resize(self, event: events.Resize) -> None:
        self.paint()

    def paint(self) -> None:
        heading = self.receipt.heading(
            self.size.width - 2, hint="▾" if self.expanded else "▸"
        )
        text = Text.assemble(("● ", "dim"), heading)
        if self.expanded:
            text.append(
                "\n  ⎿  " + self.receipt.result.replace("\n", "\n     "), style="dim"
            )
            if self.saved:
                text.append("\n     Ctrl+T 完整记录", style="dim")
        self.update(text)

    def toggle(self) -> None:
        if not self.receipt.result:
            return
        self.expanded = not self.expanded
        self.paint()

    def on_click(self, event: events.Click) -> None:
        self.toggle()
        event.stop()


class Status(Static):
    """Leave the full row to the conversation while idle."""

    _waiting = ""

    def update(self, content: str | Text = "", *, layout: bool = True) -> None:
        self._waiting = ""
        self.display = bool(content)
        super().update(content, layout=layout)

    def waiting(self, label: str) -> None:
        self.update(label)
        self._waiting = label
        self._since = monotonic()

    def advance(self) -> None:
        if self._waiting and (elapsed := monotonic() - self._since) >= 1:
            super().update(waiting_label(self._waiting, elapsed))


class Composer(TextArea):
    def __init__(self, menu: Menu, **kwargs):
        super().__init__(**kwargs)
        self.suggestions = Suggestions(menu)
        self._prompts: list[str] = []
        self._recall_index = 0

    def set_prompts(self, history: list[tuple[str, str]]) -> None:
        self._prompts = input_history(history)
        self._recall_index = len(self._prompts)

    def _recall(self, step: int) -> bool:
        """Only browse from a blank line. Leave ordinary cursor movement intact."""
        end = len(self._prompts)

        if not self.text:
            self._recall_index = end
        elif (
            self._recall_index == end
            or self.text != self._prompts[self._recall_index]
            or self.cursor_location != self.document.end
        ):
            return False
        index = self._recall_index + step
        if not 0 <= index <= end:
            return False
        self._recall_index = index
        self.load_text(self._prompts[index] if index < end else "")
        self.move_cursor(self.document.end)
        return True

    class Submitted(Message):
        pass

    class Guide(Message):
        pass

    pulse = 0
    _frames = "│╱─╲ ╱─╲"

    @property
    def _in_gap(self) -> bool:
        row, column = self.cursor_location
        char = self.document.get_line(row)[column : column + 1]
        return self.selection.is_empty and char in {"", " "}

    def advance(self) -> None:
        if self._in_gap:
            self.pulse = (self.pulse + 1) % len(self._frames)
            x, y = self.cursor_screen_offset - self.content_region.offset
            self.refresh(Region(x, y, 1, 1))

    @on(TextArea.Changed)
    @on(TextArea.SelectionChanged)
    def _sync_blink(self) -> None:
        self.suggestions.sync(self)
        # TextArea keeps the character visible when editing inside a word.
        self.cursor_blink = self.app.animation_level == "full" and not self._in_gap

    def render_line(self, y: int) -> Strip:
        line = super().render_line(y)
        if not self.has_focus or not self._in_gap:
            return line
        # Use screen cells, not character indices, for CJK, tabs and wrapped lines.
        x, row = self.cursor_screen_offset - self.content_region.offset
        if y != row or not 0 <= x < line.cell_length:
            return line
        theme = self.app.current_theme
        animated = self.app.animation_level == "full"
        glyph = self._frames[self.pulse] if animated else "▎"
        color = Color.parse(theme.primary).blend(
            Color.parse(theme.accent), 1 - abs(4 - self.pulse) / 4
        )
        style = Style(color=color.rich_color, bgcolor=theme.surface)
        return Strip.join(
            (line.crop(0, x), Strip([Segment(glyph, style)]), line.crop(x + 1))
        )

    def on_key(self, event: events.Key) -> None:
        if event.character in ("?", "？") and not self.text:
            event.stop()
            event.prevent_default()
            self.post_message(self.Guide())
            return
        if event.character == "／" and not self.text:
            event.stop()
            event.prevent_default()
            self.insert("/", maintain_selection_offset=False)
            return
        if event.key in {
            "up",
            "down",
            "tab",
            "shift+tab",
            "enter",
            "space",
            "escape",
        } and self.suggestions.handle(self, event.key):
            event.stop()
            event.prevent_default()
            return
        if (
            event.key in ("up", "down")
            and self.selection.is_empty
            and self._recall(-1 if event.key == "up" else 1)
        ):
            event.stop()
            event.prevent_default()
            return
        if event.key in ("enter", "shift+enter"):
            event.stop()
            event.prevent_default()
            if event.key == "enter":
                self.post_message(self.Submitted())
            else:
                self.insert("\n")
