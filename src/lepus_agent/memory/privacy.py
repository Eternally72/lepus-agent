"""Consent for session consolidation. Independent of normal chat history."""

import re
import sqlite3
from pathlib import Path
from typing import Protocol, runtime_checkable

from lepus_agent.storage.transaction import write_transaction

_REFUSAL = re.compile(
    r"(?:别|不要|不用|无需|不许|禁止|请勿|不必|不想让你)(?:再|帮我|替我|给我|把.{1,18}?)?"
    r"(?:记|存|保存|写入|留档|留存|学习?|提炼成技能)|忘掉|忘记|遗忘|删除记忆|"
    # A compound adjective cannot issue a command. Still scan the rest of the turn.
    r"\b(?:(?<!\bfire-and-)forget|(?:do not|don['’]t|never)\s+(?:remember|save|store|record|memorize|learn))\b",
    re.IGNORECASE,
)


def declined(text: str) -> bool:
    return bool(_REFUSAL.search(text))


@runtime_checkable
class ForgetObserver(Protocol):
    """Optional capability of a host-managed connection."""

    def finish_forget(self) -> None: ...


def finish_withdrawals(db: sqlite3.Connection) -> None:
    # A caller owning a larger transaction may still roll back the revocation.
    # Pending work on bare connections is picked up on the next runtime open.
    if not db.in_transaction and isinstance(db, ForgetObserver):
        db.finish_forget()


def session_collection(
    db: sqlite3.Connection, workspace: Path, session_id: str, mode: str | None = None
) -> str:
    """A local restriction only. Enabling cannot override the runtime write policy."""
    key = (str(workspace.resolve()), session_id)
    if mode is None:
        # Profiles predating the collection switch have no local override.
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_collection'"
        ).fetchone():
            return "on"
        row = db.execute(
            "SELECT mode FROM memory_collection WHERE workspace=? AND session_id=?", key
        ).fetchone()
        return row[0] if row else "on"
    if mode not in {"on", "off", "skip"}:
        raise ValueError("用法 /collection [on|off|skip]")
    with write_transaction(db):
        if mode == "skip" and session_collection(db, workspace, session_id) == "off":
            return "off"
        if mode == "off":
            # Removing a leased turn also prevents the returning worker from publishing.
            db.execute(
                "DELETE FROM memory_summary_inputs WHERE workspace=? AND session_id=?",
                key,
            )
            db.execute(
                """DELETE FROM memory_inbox WHERE turn_id IN (
                SELECT turn_id FROM turns WHERE workspace=? AND session_id=?)""",
                key,
            )
            db.execute(
                """DELETE FROM memory_raw WHERE turn_id IN (
                SELECT turn_id FROM turns WHERE workspace=? AND session_id=?)""",
                key,
            )
        if mode == "on":
            db.execute(
                "DELETE FROM memory_collection WHERE workspace=? AND session_id=?", key
            )
        else:
            db.execute(
                "INSERT OR REPLACE INTO memory_collection VALUES(?,?,?)", (*key, mode)
            )
    if mode == "off":
        finish_withdrawals(db)
    return mode


def allow_completed_turn(
    db: sqlite3.Connection, workspace: Path, session_id: str
) -> bool:
    mode = session_collection(db, workspace, session_id)
    if mode == "skip":
        session_collection(db, workspace, session_id, "on")
    return mode == "on"
