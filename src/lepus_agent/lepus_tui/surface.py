"""Welcome artwork and the message composer. Motion never edits the document."""

from rich.segment import Segment
from rich.style import Style
from textual import events, on
from textual.color import Color
from textual.geometry import Region
from textual.message import Message
from textual.strip import Strip
from textual.widgets import Static, TextArea

from lepus_agent.branding import terminal_logo
from lepus_agent.commands.completion import Menu

from .completion import Suggestions


class Welcome(Static):
    """Keep the mark fixed and light up a few cells along its diagonal."""

    phase = 0
    _stars: tuple[tuple[int, int, int], ...] = ()
    _trail = (
        "·  ",
        "·  ",
        " · ",
        " · ",
        " ✧ ",
        " ✦ ",
        " ✧ ",
        " · ",
        "  ·",
        "  ·",
        "   ",
        "   ",
    )

    def on_resize(self, event: events.Resize) -> None:
        width, height = event.size
        logo = terminal_logo(width, height, caption="今天想做什么？")
        self.update(logo, layout=False)
        rows = logo.split("\n", allow_blank=True)
        margin = (width - max((row.cell_len for row in rows), default=0)) // 2
        self._stars = ()
        if len(rows) < 8 or margin < 9:
            return
        top = (height - len(rows)) // 2
        bottom = top + len(rows) - 1
        # Each star has three cells of its own and a different phase offset.
        self._stars = (
            (0, bottom - 2, 0),
            (margin // 2 - 1, bottom - 1, 4),
            (margin - 4, top + 3, 6),
            (width - margin + 1, top + 2, 9),
            (width - margin // 2 - 2, top + 1, 5),
            (width - 3, bottom - 3, 2),
        )

    def advance(self) -> None:
        if self._stars:
            self.phase = (self.phase + 1) % len(self._trail)
            self.refresh(*(Region(x, y, 3, 1) for x, y, _ in self._stars))

    def render_line(self, y: int) -> Strip:
        line = super().render_line(y)
        for x, row, delay in self._stars:
            if row == y:
                theme = self.app.current_theme
                style = Style(color=theme.accent, bgcolor=theme.background)
                star = self._trail[(self.phase + delay) % len(self._trail)]
                line = Strip.join(
                    (line.crop(0, x), Strip([Segment(star, style)]), line.crop(x + 3))
                )
        return line


class Composer(TextArea):
    def __init__(self, menu: Menu, **kwargs):
        super().__init__(**kwargs)
        self.suggestions = Suggestions(menu)

    class Submitted(Message):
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
        if event.key in ("enter", "shift+enter"):
            event.stop()
            event.prevent_default()
            if event.key == "enter":
                self.post_message(self.Submitted())
            else:
                self.insert("\n")
