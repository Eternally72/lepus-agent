"""Plain display text and keyboard conventions shared by the two editors."""

from collections.abc import Iterator
from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.text import Text

if TYPE_CHECKING:
    from .completion import Menu

HELP_HINT = "F1 快捷键"
_COMMON = [
    ("/", "命令"),
    ("Tab", "补全"),
    ("↑ ↓", "输入历史"),
    ("Esc", "返回"),
    ("Ctrl+J", "换行"),
    ("Ctrl+O", "工具摘录"),
]
_TUI = [
    ("Ctrl+S", "会话"),
    ("Ctrl+N", "新建"),
    ("Ctrl+T", "工具记录"),
    ("Ctrl+R", "记忆"),
    ("Ctrl+K", "技能"),
    ("Ctrl+P", "提案"),
    ("F2", "主题"),
    ("Ctrl+Q", "退出"),
    ("Ctrl+Home", "开头"),
    ("Ctrl+End", "最新"),
]
_CLI = [
    ("/sessions", "会话"),
    ("/tools", "工具记录"),
    ("Ctrl+C", "中断"),
]


def one_line(value: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


def display_fragment(value: str) -> str:
    """Plain terminal preview. A partial link or control sequence is never live."""
    return "".join(c for c in value if c.isprintable() or c in "\n\t")


def summary_text(value: str) -> str:
    """A provider may send a bold Markdown heading before its plain summary."""
    first, newline, rest = value.partition("\n")
    heading = first.strip()
    if heading.startswith("**") and heading.endswith("**") and heading.count("**") == 2:
        return heading[2:-2] + newline + rest
    return value


def waiting_label(label: str, elapsed: float) -> str:
    """Animate longer waits without flashing for quick local calls."""
    if elapsed < 1:
        return label
    frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    return f"{frames[int(elapsed * 8) % len(frames)]} {label}  {int(elapsed)} 秒"


def command_row(name: str, description: str, key_width: int) -> Text:
    """A single display row. Truncating a long suggestion never changes its value."""
    key = Text(name, style="bold")
    key.truncate(key_width, overflow="ellipsis", pad=True)
    return Text.assemble(key, "  ", description)


def suggestion_rows(menu: Menu, width: int, count: int) -> Iterator[tuple[Text, bool]]:
    longest = max((cell_len(item.value) for item in menu.items), default=0)
    column = min(max(12, longest), max(12, width // 2))
    for item, selected in menu.visible(count):
        row = command_row(item.value, item.description, column)
        row.truncate(max(0, width - 2), overflow="ellipsis", pad=True)
        yield row, selected


def input_history(history: list[tuple[str, str]]) -> list[str]:
    """Restore only user prompts. Escape leading slashes so recalled text stays literal."""
    return [
        "/" + text if text.startswith("/") else text
        for role, text in history
        if role == "user"
    ]


def shortcut_guide(width: int, *, tui: bool) -> Text:
    keys = _COMMON + (_TUI if tui else _CLI)
    columns = max(1, min(4, width // 17))
    lines = []
    for i in range(0, len(keys), columns):
        line = Text()
        for key, label in keys[i : i + columns]:
            key_width = max(len(key) + 1, min(10, width // columns - 9))
            entry = Text.assemble((key.ljust(key_width), "bold"), label)
            entry.truncate(width // columns, overflow="ellipsis", pad=True)
            line.append(entry)
        lines.append(line)
    return Text("\n").join(lines)
