"""Plain display text and keyboard conventions shared by the two editors."""

from rich.text import Text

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
