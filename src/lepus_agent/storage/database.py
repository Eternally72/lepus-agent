"""Connection lifetimes for local state, read-only browsing and isolated tests."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

STATE_FILE = "state.db"
# Interactive suggestions can opt out of waiting without changing normal reads.
read_timeout = ContextVar("lepus_read_timeout", default=5.0)


@contextmanager
def open_database[Connection: sqlite3.Connection = sqlite3.Connection](
    home: Path | None, *, factory: type[Connection] = sqlite3.Connection
) -> Iterator[Connection]:
    """Open a bare connection. An explicit None selects a private in-memory DB."""
    if home is not None:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = home / STATE_FILE if home is not None else ":memory:"
    with closing(sqlite3.connect(path, factory=factory)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        yield db


@contextmanager
def open_readonly(home: Path) -> Iterator[sqlite3.Connection | None]:
    """Never create a missing profile or migrate an existing one."""
    path = home / STATE_FILE
    if not path.is_file():
        yield None
        return
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=read_timeout.get())) as db:
        db.execute("PRAGMA foreign_keys=ON")
        yield db
