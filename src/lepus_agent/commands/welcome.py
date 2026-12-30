"""A three-line introduction in the normal conversation scrollback."""

from dataclasses import dataclass
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text

from lepus_agent.branding import WELCOME_MARK

from .presentation import one_line

if TYPE_CHECKING:
    from lepus_agent.terminal import Conversation


@cache
def _version() -> str:
    try:
        return "v" + version("lepus-agent")
    except PackageNotFoundError:
        return ""


def model_label(chat: Conversation) -> str:
    model = one_line(chat.model)
    if chat.settings and chat.settings.subscription:
        return f"{chat.settings.subscription.provider.name} · {model}"
    return model


@dataclass(frozen=True)
class WelcomeCard:
    model: str
    folder: str

    @classmethod
    def current(cls, chat: Conversation) -> WelcomeCard:
        project = Path.cwd()
        folder = project.name or project.anchor
        try:
            home = Path.home()
            if project.is_relative_to(home):
                folder = str(Path("~") / project.relative_to(home))
        except OSError, RuntimeError:
            pass
        return cls(model_label(chat), one_line(folder))

    def render(self, width: int, height: int, *, star: str = "✦") -> Text:
        if width <= 0 or height <= 0:
            return Text()
        title = Text.assemble(("Lepus Agent", "bold"), (" " + _version(), "dim"))
        rows = [title, Text(self.model, "dim"), Text(self.folder, "dim")]
        lines = []
        for mark, line in zip(WELCOME_MARK, rows[:height]):
            if width >= 36 and height >= 3:
                line = Text.assemble((mark.replace("✦", star), "bold"), "   ", line)
            line.truncate(width, overflow="ellipsis")
            lines.append(line)
        return Text("\n").join(lines)
