"""Resolve one live, domain-scoped decision and apply it in the same transaction."""

import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager

from lepus_agent.storage.transaction import write_transaction


@contextmanager
def review_one[T](
    db: sqlite3.Connection,
    identifier: str,
    load: Callable[[], Iterable[tuple[str, T]]],
    *,
    stale: str,
) -> Iterator[T]:
    """A stale, replayed or ambiguous identifier cannot authorize another item."""
    with write_transaction(db):
        matches = [item for key, item in load() if key == identifier]
        if len(matches) != 1:
            raise ValueError(stale)
        yield matches[0]
