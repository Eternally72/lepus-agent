"""Run an ordered sequence of SQLite migrations as one atomic upgrade."""

import sqlite3
from collections.abc import Callable, Sequence

from .transaction import new_transaction


def schema_version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA user_version").fetchone()[0]


def apply_migrations(
    db: sqlite3.Connection,
    migrations: Sequence[Sequence[str | Callable[[sqlite3.Connection], None]]],
    *,
    bootstrap: Sequence[str] = (),
) -> None:
    """Each step advances user_version once. A current DB needs no writer lock."""

    def current() -> int:
        version = schema_version(db)
        if version > len(migrations):
            raise ValueError("资料库版本较新，请先升级 Lepus")
        if version < 0:
            raise ValueError("资料库版本无效")
        return version

    if current() == len(migrations):
        return
    # Callers upgrading a legacy connection may have SQLite defaults.
    db.execute("PRAGMA foreign_keys=ON")
    with new_transaction(db, write=True):
        # Another connection may have upgraded while we waited for the lock.
        version = current()
        if version == len(migrations):
            return
        for statement in bootstrap:
            db.execute(statement)
        for step in migrations[version:]:
            for statement in step:
                if callable(statement):
                    statement(db)
                else:
                    db.execute(statement)
            version += 1
            db.execute(f"PRAGMA user_version={version}")
