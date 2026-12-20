"""Durable evidence between local approval, file replacement and SQLite commit."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import write_transaction

from .patch import Change

BLOCKED = "存在待核对的沙箱写入，请先使用 /sandbox check"
_SELECT = "SELECT revision,payload FROM sandbox_changes WHERE workspace=? AND slot=?"


@dataclass(frozen=True)
class Intent:
    revision: str
    operation: str
    attempt: str


def intent(db: sqlite3.Connection, project: str) -> Intent | None:
    if schema_version(db) < 32:
        return None
    row = db.execute(
        "SELECT revision,operation,attempt FROM sandbox_writes WHERE workspace=?",
        (project,),
    ).fetchone()
    return Intent(*row) if row else None


def proposal(
    db: sqlite3.Connection, project: str, action: str
) -> tuple[str, str] | None:
    return db.execute(
        _SELECT, (project, "undo" if action == "undo" else "pending")
    ).fetchone()


def begin(
    db: sqlite3.Connection, project: str, action: str, row: tuple[str, str]
) -> Intent:
    """Commit evidence before the first file change, leaving the original patch intact."""
    mark = Intent(row[0], action, uuid4().hex)
    with write_transaction(db):
        if intent(db, project):
            raise ValueError(BLOCKED)
        if proposal(db, project, action) != row:
            raise ValueError("待审版本已变化，请重新预览")
        db.execute(
            "INSERT INTO sandbox_writes VALUES (?,?,?,?)",
            (project, mark.revision, action, mark.attempt),
        )
    return mark


def finish(
    db: sqlite3.Connection,
    project: str,
    action: str,
    row: tuple[str, str],
    mark: Intent | None,
    *,
    applied: bool = True,
) -> None:
    """Commit or clear exactly the reviewed attempt. Never touches a workspace file."""
    with write_transaction(db):
        if intent(db, project) != mark or proposal(db, project, action) != row:
            raise ValueError("待审版本已变化，请重新预览")
        if mark:
            db.execute(
                "DELETE FROM sandbox_writes WHERE workspace=? AND attempt=?",
                (project, mark.attempt),
            )
        if not applied:
            return
        db.execute(
            "DELETE FROM sandbox_changes WHERE workspace=? AND revision=?",
            (project, row[0]),
        )
        state = {"apply": "applied", "undo": "undone", "discard": "discarded"}[action]
        db.execute(
            "UPDATE sandbox_receipts SET state=? WHERE revision=?", (state, row[0])
        )
        if action == "apply":
            db.execute(
                "INSERT OR REPLACE INTO sandbox_changes VALUES (?, 'undo', ?, ?)",
                (project, *row),
            )


def inspect(root: Path, home: Path, patch: list[Change]) -> tuple[str, ...]:
    states = []
    for item in patch:
        for candidate, label in ((item, "原状态"), (item.inverse(), "目标状态")):
            try:
                candidate.check_current(root, home)
            except ValueError:
                continue
            states.append(label)
            break
        else:
            states.append("无法确认")
    return tuple(states)
