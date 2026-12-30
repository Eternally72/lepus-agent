"""Shared terminal artwork, shipped with the Python package."""

from functools import cache
from importlib.resources import files

from rich.text import Text

# Five rows of the Lepus mark leave room for the model and working folder.
WELCOME_MARK = (
    "    ⢀⣴⣿⠟",
    "  ⢀⣼⡿⣫⣵⣶⣶⠶",
    "  ⣼⠏⠞⠋⡀  ⣶⠆",
    " ⢰⠃  ⠈⠻⠁⢀⡠",
    " ⢾⠷⠿⠿⠿⠿⠟⠋",
)

_LETTERS = (
    "█    █▀▀  █▀█  █ █  █▀▀",
    "█    █▀▀  █▀▀  █ █  ▀▀█",
    "▀▀▀  ▀▀▀  ▀    ▀▀▀  ▀▀▀",
)


@cache
def _rows(name: str) -> list[str]:
    return files(__package__).joinpath(name).read_text(encoding="utf-8").splitlines()


def terminal_logo(
    width: int,
    height: int,
    *,
    caption: str = "PERSONAL AI AGENT",
    ascii_only: bool = False,
) -> Text:
    """Pick the largest mark that fits, keeping the label on a single line."""
    if width <= 0 or height <= 0:
        return Text()
    if ascii_only:
        rows = _rows("ascii.txt")
        if height >= len(rows) and width >= max(map(len, rows)):
            return Text("\n".join(rows))
        return Text("Lepus Agent"[:width])

    label = Text(" ".join(caption.split()))
    right = len(_LETTERS[0])
    for name in ("mark.txt", "compact.txt"):
        rows = _rows(name)
        left = max(map(len, rows)) + 3
        if height < len(rows) or width < left + right:
            continue
        label.truncate(right, overflow="ellipsis")
        label.align("center", right)
        lines = [*_LETTERS, "", label.plain]
        offset = (len(rows) - len(lines)) // 2
        art = rows.copy()
        for i, line in enumerate(lines, offset):
            art[i] = (art[i].ljust(left) + line).rstrip()
        return Text("\n".join(art))

    title = Text("Lepus Agent")
    title.truncate(width)
    if height >= 2 and label and label.cell_len <= width:
        title.append("\n" + label.plain)
    return title
