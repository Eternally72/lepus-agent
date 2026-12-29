"""Pure editor transitions. Completion can only edit a draft, never run it."""

import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.storage.database import read_timeout

from . import usage
from .actions import actions
from .providers import arguments
from .registry import Surface, canonical_name, catalog

type Draft = tuple[str, int]


@dataclass(frozen=True, slots=True)
class Choice:
    value: str
    description: str
    dynamic: bool = False

    def rank(self, prefix: str) -> int | None:
        if self.value == prefix:
            return 0
        if self.value.casefold().startswith(prefix.casefold()):
            return 1
        if self.dynamic:
            if self.value.startswith(("global/", "project/")) and self.value.split(
                "/", 1
            )[1].startswith(prefix):
                return 1
            return None
        keyword = prefix.removeprefix("/")
        if not keyword.isascii() and keyword in self.description:
            return 2 if self.description.startswith(keyword) else 3
        return None


def choices(
    prefix: str,
    surface: Surface,
    path: tuple[str, ...],
    values: list[Choice],
    counts: Counter[str],
) -> list[Choice]:
    if len(path) == 1:
        pool = [Choice(key, label) for key, label in actions(path[0], surface).items()]
    elif path:
        pool = []
    else:
        pool = [Choice(cmd.name, cmd.description) for cmd in catalog(surface)]
    if (
        prefix.startswith("#")
        and path
        and path[0]
        in {"/schedule", "/inbox", "/tasks", "/task", "/runs", "/usage", "/context"}
    ):
        pool.extend(Choice("#" + item.value, item.description, True) for item in values)
    else:
        pool.extend(values)
    matches = [(rank, item) for item in pool if (rank := item.rank(prefix)) is not None]
    matches.sort(key=lambda pair: (pair[0], -counts[pair[1].value] if not path else 0))
    return [item for _, item in matches]


class Menu:
    def __init__(
        self,
        surface: Surface,
        home: Path | None = None,
        skill_activation: str | None = None,
    ):
        self._skill_activation = skill_activation
        self._home = home
        self._counts = usage.counts(home)
        self._path: tuple[str, ...] = ()
        self._arguments: list[Choice] | None = []
        self.surface = surface
        self.items: list[Choice] = []
        self.index = 0
        self._current: Draft = ("", 0)
        self._original = self._current
        self._cycling = False
        self._moved = False

    def record(self, name: str) -> None:
        usage.record(self._counts, self._home, canonical_name(name, self.surface))

    def update(self, text: str, cursor: int) -> None:
        if (text, cursor) == self._current:
            return
        self._current = self._original = (text, cursor)
        self.index = 0
        self._cycling = self._moved = False
        self.items = []
        if "\n" in text or (text[cursor:] and not text[cursor].isspace()):
            return
        if not text.startswith(("/", "$")) or text.startswith("//") or not cursor:
            self._path = ()
            self._arguments = []
            return
        before = text[:cursor]
        parts = before.split()
        prefix = "" if before[-1].isspace() else parts.pop()
        if text.startswith("$"):
            if parts or prefix[1:].isdecimal():
                return
            parts = ["$"]
            prefix = prefix[1:]
        if len(parts) > 2:
            return
        if parts:
            parts[0] = canonical_name(parts[0], self.surface)
        self._start = cursor - len(prefix)
        path = tuple(parts)
        if path != self._path or self._arguments is None:
            self._path = path
            self._arguments = []
            if self._home and path:
                try:
                    with read_timeout.set(0.0):
                        self._arguments = [
                            Choice(*row, dynamic=True)
                            for row in arguments(
                                self._home, path, self.surface, self._skill_activation
                            )
                        ]
                except sqlite3.OperationalError:
                    # Retry the same command path on the next keystroke.
                    self._arguments = None
                except OSError, ValueError, sqlite3.Error:
                    # A missing or busy catalog must not break editing.
                    pass
        self.items = choices(
            prefix, self.surface, path, self._arguments or [], self._counts
        )

    def visible(self, limit: int) -> list[tuple[Choice, bool]]:
        start = max(0, min(self.index - limit // 2, len(self.items) - limit))
        return [
            (item, i == self.index)
            for i, item in enumerate(self.items[start : start + limit], start)
        ]

    def key(self, key: str) -> Draft | None:
        """Return the replacement draft or None for the editor's normal binding."""
        if not self.items:
            return None
        if key == "escape":
            self.items = []
            self._current = self._original
            return self._current
        if key in ("up", "down"):
            self.index = (self.index + (1 if key == "down" else -1)) % len(self.items)
            self._moved = True
            return self._current
        if key in ("tab", "shift+tab"):
            if not self._moved and (self._cycling or key == "shift+tab"):
                self.index = (self.index + (1 if key == "tab" else -1)) % len(
                    self.items
                )
            self._cycling = True
            self._moved = False
        elif key not in ("enter", "space"):
            return None

        text, cursor = self._original
        value = text[: self._start] + self.items[self.index].value
        draft = (value + text[cursor:], len(value))
        if not self._moved and not self._cycling:
            # Exact aliases, free text and identifiers must survive Space and Enter.
            if (
                not self._path
                and canonical_name(text[:cursor], self.surface) != text[:cursor]
            ):
                return None
            if self._path and (
                cursor == self._start
                or self._path in {("/learn",), ("/skills",), ("/open",)}
                or self.items[self.index].dynamic
            ):
                return None
        if key == "enter":
            if draft == self._current:
                return None
            self.update(*draft)
        elif key == "space":
            if text[cursor:]:
                return None
            draft = (value + " ", len(value) + 1)
            self.update(*draft)
        self._current = draft
        return draft
