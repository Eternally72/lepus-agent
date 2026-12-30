"""A small, read-only snapshot shared by the two interactive prompts."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from rich.text import Text

from lepus_agent.branding import WELCOME_MARK
from lepus_agent.sessions.history import SessionSummary, list_sessions
from lepus_agent.storage.database import read_timeout

from .presentation import one_line


@cache
def _version() -> str:
    try:
        return "v" + version("lepus-agent")
    except PackageNotFoundError:
        return ""


def _age(item: SessionSummary, now: datetime) -> str:
    if isinstance(item.last_active, (int, float)):
        try:
            at = datetime.fromtimestamp(item.last_active)
        except OverflowError, OSError, ValueError:
            return f"{item.turns} 轮"
        days = (now.date() - at.date()).days
        if 0 <= (now - at).total_seconds() < 60:
            return "刚刚"
        if days == 0:
            return at.strftime("%H:%M")
        if days == 1:
            return "昨天"
        if 1 < days < 7:
            return "周" + "一二三四五六日"[at.weekday()]
        return at.strftime("%m/%d" if at.year == now.year else "%Y/%m")
    return f"{item.turns} 轮"


def _fit(value: Text, width: int, *, center: bool = False) -> Text:
    value.truncate(width, overflow="ellipsis")
    value.align("center" if center else "left", width)
    return value


def _pair(left: Text, right: str, width: int) -> Text:
    tail = Text(right, "dim")
    if width < tail.cell_len + 8:
        return _fit(left, width)
    return Text.assemble(_fit(left, width - tail.cell_len - 1), " ", tail)


@dataclass(frozen=True)
class WelcomeCard:
    model: str
    folder: str
    recent: tuple[SessionSummary, ...]
    unavailable: bool = False

    @classmethod
    def load(cls, home: Path, model: str) -> WelcomeCard:
        project = Path.cwd()
        folder = project.name or project.anchor
        try:
            if project.is_relative_to(Path.home()):
                folder = str(Path("~") / project.relative_to(Path.home()))
        except OSError, RuntimeError:
            pass
        try:
            with read_timeout.set(0.0):
                recent = tuple(list_sessions(home, project, recent=3))
        except OSError, sqlite3.Error, ValueError:
            return cls(one_line(model), one_line(folder), (), unavailable=True)
        return cls(one_line(model), one_line(folder), recent)

    def render(self, width: int, height: int, *, tui: bool) -> Text:
        """Size by terminal cells. All interpolated strings are literal text."""
        if width <= 0 or height <= 0:
            return Text()
        version = _version()
        title = Text.assemble(("Lepus Agent", "bold"), (" " + version, "dim"))
        if width < 36 or height < 8:
            lines = [title, Text(self.model), Text(self.folder, "dim")]
            return Text("\n").join(
                _fit(line, max(1, width)) for line in lines[: max(1, height)]
            )
        wide = width >= 62 and height >= 9
        left = int(width * 0.44) if wide else 0
        inner = width - left - (7 if wide else 6)
        now = datetime.now()
        more = "Ctrl+S 查看全部" if tui and inner >= 32 else "Ctrl+S" if tui else ""
        history = [_pair(Text("最近会话", "bold"), more, inner)]
        for item in self.recent[: 3 if wide else 2]:
            label = one_line(item.title) or "未命名会话"
            history.append(_pair(Text(label), _age(item, now), inner))
        if not self.recent:
            history.append(
                _fit(
                    Text(
                        "暂时无法读取会话" if self.unavailable else "暂无会话记录",
                        "dim",
                    ),
                    inner,
                )
            )
        actions = Text.assemble(
            ("/new", "bold"),
            (" 新会话   ", "dim"),
            ("/sessions", "bold"),
            (" 续聊", "dim"),
        )
        title.truncate((left - 4) if wide else (width - 6), overflow="ellipsis")
        heading = Text.assemble(("╭─ ", "dim"), title, " ")

        def edge(s: str) -> Text:
            return Text(s, "dim")

        if wide:
            heading.append(
                edge(
                    "─" * (left + 1 - heading.cell_len)
                    + "┬"
                    + "─" * (width - left - 3)
                    + "╮"
                )
            )
            rows = [heading]
            rail = [Text(line.ljust(11), "bold") for line in WELCOME_MARK]
            rail.extend([Text(self.model, "bold"), Text(self.folder, "dim")])
            while len(history) < 4:
                history.append(Text(" " * inner))
            history.extend([edge("─" * inner), _fit(actions, inner), Text(" " * inner)])
            for mark, entry in zip(rail, history, strict=True):
                rows.append(
                    Text.assemble(
                        edge("│ "),
                        _fit(mark, left - 2, center=True),
                        edge(" │  "),
                        entry,
                        edge("  │"),
                    )
                )
            rows.append(edge("╰" + "─" * left + "┴" + "─" * (width - left - 3) + "╯"))
        else:
            heading.append(edge("─" * (width - heading.cell_len - 1) + "╮"))
            rows = [heading]
            content = [
                _pair(Text(self.folder), self.model, inner),
                edge("─" * inner),
                *history,
            ]
            while len(content) < 5:
                content.append(Text(" " * inner))
            content.append(_fit(actions, inner))
            for entry in content:
                rows.append(Text.assemble(edge("│  "), entry, edge("  │")))
            rows.append(edge("╰" + "─" * (width - 2) + "╯"))
        return Text("\n").join(rows)
