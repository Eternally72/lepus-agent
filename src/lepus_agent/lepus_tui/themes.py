"""Lepus palettes and the local, per-profile TUI preference."""

from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import ClassVar

from rich.text import Text
from rich.theme import Theme as RichTheme
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import OptionList, Static

# Keep large surfaces close to neutral even after Rich maps them to xterm-256.
# Primary is for text, accent for edges and tint for highlighted rows.
THEMES = {
    "墨黑": Theme(
        name="ink",
        dark=True,
        background="#111111",
        surface="#111111",
        foreground="#E9E9E9",
        primary="#FAFAFA",
        accent="#888888",
        error="#FFAAAA",
        warning="#F2CA8F",
        variables={"muted": "#AAAAAA", "tint": "#303030"},
    ),
    "素白": Theme(
        name="paper",
        dark=False,
        background="#FFFFFF",
        surface="#FFFFFF",
        foreground="#242424",
        primary="#0A0A0A",
        accent="#929292",
        error="#A02E3B",
        warning="#87520F",
        variables={"muted": "#646464", "tint": "#EDEDED"},
    ),
    "雾蓝": Theme(
        name="mist",
        dark=False,
        background="#F6F9FC",
        surface="#FFFFFF",
        foreground="#262D32",
        primary="#26638F",
        accent="#97BFE3",
        error="#A02E3B",
        warning="#87520F",
        variables={"muted": "#566A78", "tint": "#DFEAFC"},
    ),
    "薄荷": Theme(
        name="mint",
        dark=False,
        background="#F3F9F6",
        surface="#FFFFFF",
        foreground="#232E29",
        primary="#21664F",
        accent="#88C7A9",
        error="#A02E3B",
        warning="#87520F",
        variables={"muted": "#546D63", "tint": "#E1EFE9"},
    ),
    "暖砂": Theme(
        name="sand",
        dark=False,
        background="#FCF8F2",
        surface="#FFFDF9",
        foreground="#39322D",
        primary="#88552B",
        accent="#DFB285",
        error="#A02E3B",
        warning="#87520F",
        variables={"muted": "#74604E", "tint": "#F9E8CC"},
    ),
    "石墨": Theme(
        name="graphite",
        dark=True,
        background="#202123",
        surface="#2C2D30",
        foreground="#F2F1EE",
        primary="#E2E2E2",
        accent="#A4A6AA",
        error="#FFA8AA",
        warning="#F5CA8F",
        variables={"muted": "#B0B2B6", "tint": "#404145"},
    ),
}
LABELS = {theme.name: label for label, theme in THEMES.items()}
DEFAULT_THEME = "ink"
PREFERENCE = "tui-theme"


def code_theme(theme: Theme) -> str:
    if theme.name in {"paper", "ink"}:
        return "mono"
    return "monokai" if theme.dark else "friendly"


def markdown_theme(theme: Theme) -> RichTheme:
    return RichTheme(
        {
            "markdown.h1": f"bold {theme.primary}",
            "markdown.code": f"bold {theme.primary} on {theme.variables['tint']}",
            "markdown.h2": f"bold {theme.primary}",
            "markdown.h3": f"bold {theme.primary}",
            "markdown.block_quote": theme.variables["muted"],
            "markdown.link": f"underline {theme.primary}",
            "markdown.link_url": f"underline {theme.primary}",
            "markdown.item.number": f"bold {theme.primary}",
            "markdown.table.border": theme.accent,
            "markdown.table.header": f"bold {theme.primary}",
        }
    )


def load_theme(home: Path) -> str:
    path = home / PREFERENCE
    try:
        if path.is_file() and not path.is_symlink():
            name = path.read_text(encoding="utf-8").strip()
            if name in LABELS:
                return name
    except OSError, UnicodeError:
        pass
    return DEFAULT_THEME


def save_theme(home: Path, name: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=home, delete_on_close=False) as temp:
        temp.write(f"{name}\n".encode())
        temp.close()
        Path(temp.name).replace(home / PREFERENCE)


class ThemePicker(ModalScreen[str | None]):
    BINDINGS: ClassVar = [("escape,f2", "dismiss", "取消")]

    def __init__(self, current: str) -> None:
        super().__init__()
        self.current = current
        self.names = tuple(LABELS)

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static("外观主题", classes="title")
            choices = []
            for label, theme in THEMES.items():
                row = Text.assemble(
                    ("● ", theme.primary),
                    ("● ", theme.variables["muted"]),
                    ("●   ", theme.accent),
                    label,
                )
                if theme.name == self.current:
                    row.append("   ✓")
                choices.append(row)
            options = OptionList(*choices)
            options.highlighted = self.names.index(self.current)
            yield options
            yield Static("↑ ↓ 预览   Enter 保存   Esc 取消", classes="hint")

    def on_option_list_option_highlighted(
        self, event: OptionList.OptionHighlighted
    ) -> None:
        self.app.theme = self.names[event.option_index]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.names[event.option_index])
