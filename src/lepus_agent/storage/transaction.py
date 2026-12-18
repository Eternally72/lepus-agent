"""Explicit SQLite transaction boundaries for snapshots and writes."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def new_transaction(db: sqlite3.Connection, *, write: bool) -> Iterator[None]:
    """Own the commit, reserving a writer before reads when requested."""
    # BEGIN must fail outside the context that would roll back a caller's work.
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    with db:
        yield


@contextmanager
def write_transaction(db: sqlite3.Connection) -> Iterator[None]:
    """Join a caller's transaction or commit the whole operation on success."""
    if db.in_transaction:
        yield
        return
    with new_transaction(db, write=True):
        yield
