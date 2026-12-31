"""Stored conversations and read-only browsing scoped to one workspace."""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from lepus_agent.provider.base import (
    AssistantMessage,
    Message,
    TextMessage,
    replay_fields,
)
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import write_transaction
from lepus_agent.tools.base import ToolCall, ToolResult

REPLAY_TURNS = 20


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    title: str
    turns: int
    last_active: float | None = None


@contextmanager
def _reader(home: Path) -> Iterator[sqlite3.Connection | None]:
    """Browse committed turns without acquiring a writer's session lock."""
    with open_readonly(home) as db:
        if db is None:
            yield None
            return
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'"
        ).fetchone()
        yield db if exists else None


def _scope(db: sqlite3.Connection, workspace: Path | None) -> tuple[str, tuple]:
    # Read-only clients can open a pre-migration database before the first turn.
    if (
        workspace is None
        or not db.execute(
            "SELECT 1 FROM pragma_table_info('turns') WHERE name='workspace'"
        ).fetchone()
    ):
        return "", ()
    return " AND (workspace IS NULL OR workspace=?)", (str(workspace.resolve()),)


def list_sessions(
    home: Path, workspace: Path | None = None, *, recent: int | None = None
) -> list[SessionSummary]:
    """List completed conversations, newest first, without creating a profile."""
    with _reader(home) as db:
        if db is None:
            return []
        scope, params = _scope(db, workspace)
        # Only show titles with a known project on the automatic welcome screen.
        # Explicit session browsing still supports legacy, unscoped histories.
        timestamp = "NULL"
        if recent is not None:
            if not scope or recent <= 0:
                return []
            scope = " AND workspace=?"
            timestamp = """(SELECT e.timestamp FROM turns AS last
                JOIN run_events AS e ON e.turn_id=last.turn_id
                WHERE last.id=s.last_id AND e.kind='turn.completed' LIMIT 1)"""
        if schema_version(db) >= 78:
            scope += " AND data_only=0"
        rows = db.execute(
            f"""
            SELECT s.session_id, substr(json_extract(t.messages, '$[0].content'), 1, 80),
                   s.turns, {timestamp}
            FROM (
                SELECT session_id, MIN(id) AS first_id, MAX(id) AS last_id, COUNT(*) AS turns
                FROM turns WHERE 1 {scope} GROUP BY session_id
            ) AS s JOIN turns AS t ON t.id = s.first_id
            ORDER BY s.last_id DESC LIMIT ?
        """,
            (*params, -1 if recent is None else recent),
        )
        return [
            SessionSummary(sid, " ".join((title or "").split()), count, at)
            for sid, title, count, at in rows
        ]


def require_chat_session(
    db: sqlite3.Connection, session_id: str, workspace: Path | None
) -> None:
    if schema_version(db) < 78:
        return
    project = str(workspace.resolve()) if workspace is not None else None
    if db.execute(
        """SELECT 1 FROM turns WHERE session_id=? AND data_only=1
        AND (? IS NULL OR workspace IS NULL OR workspace=?) LIMIT 1""",
        (session_id, project, project),
    ).fetchone():
        raise ValueError("独立资料分析不能作为对话继续。请在 /inbox 查看结果。")


def _load(
    db: sqlite3.Connection, session_id: str, workspace: Path | None
) -> list[Message]:
    require_chat_session(db, session_id, workspace)
    scope, params = _scope(db, workspace)
    rows = db.execute(
        f"SELECT messages FROM turns WHERE session_id = ? {scope} ORDER BY id DESC LIMIT ?",
        (session_id, *params, REPLAY_TURNS),
    ).fetchall()
    return [
        decode_message(item) for (turn,) in reversed(rows) for item in json.loads(turn)
    ]


def read_history(
    home: Path, session_id: str, workspace: Path | None = None
) -> list[Message]:
    with _reader(home) as db:
        return _load(db, session_id, workspace) if db is not None else []


def read_turn(home: Path, workspace: Path, turn_id: str) -> list[Message]:
    """Look up the just-committed turn without replaying unrelated conversations."""
    with _reader(home) as db:
        if db is None:
            return []
        row = db.execute(
            "SELECT messages FROM turns WHERE turn_id=? AND workspace=?",
            (turn_id, str(workspace.resolve())),
        ).fetchone()
        return [decode_message(item) for item in json.loads(row[0])] if row else []


def read_answer(db: sqlite3.Connection, workspace: Path, turn_id: str) -> str | None:
    """Read only the final response of the requested turn in this project."""
    row = db.execute(
        "SELECT json_extract(messages,'$[#-1].content') FROM turns WHERE turn_id=? AND workspace=?",
        (turn_id, str(workspace.resolve())),
    ).fetchone()
    return row[0] if row else None


def encode_message(message: Message) -> dict:
    if isinstance(message, TextMessage):
        return asdict(message)
    role = "assistant" if isinstance(message, AssistantMessage) else "tool"
    return {"role": role, **replay_fields(message)}


def decode_message(row: dict) -> Message:
    match row["role"]:
        case "user":
            return TextMessage("user", row["content"])
        case "tool":
            return ToolResult(row["tool_call_id"], row["content"])
        case "assistant":
            calls = tuple(ToolCall(**call) for call in row["tool_calls"])
            return AssistantMessage(row["content"], calls, row.get("reasoning_content"))
        case role:
            raise ValueError(f"会话中出现未知消息角色 {role!r}")


class SessionHistory:
    """Store turns on an initialized connection owned by the caller."""

    def __init__(
        self, db: sqlite3.Connection, session_id: str, workspace: Path | None = None
    ):
        self.db = db
        self.session_id = session_id
        self.workspace = workspace.resolve() if workspace else None
        self.data_only = False

    def isolate(self) -> None:
        """The caller holds the session lock. Never attach external data to a chat."""
        if self.db.execute(
            "SELECT 1 FROM turns WHERE session_id=? AND (workspace IS NULL OR workspace=?) LIMIT 1",
            (self.session_id, str(self.workspace)),
        ).fetchone():
            raise ValueError("独立资料分析需要空会话")
        self.data_only = True

    def load(self) -> list[Message]:
        return _load(self.db, self.session_id, self.workspace)

    def append_turn(
        self, messages: Sequence[Message], *, turn_id: str | None = None
    ) -> None:
        payload = json.dumps(
            [encode_message(message) for message in messages], ensure_ascii=False
        )
        with write_transaction(self.db):
            cursor = self.db.execute(
                "INSERT INTO turns(session_id, messages, turn_id, workspace) VALUES (?, ?, ?, ?)",
                (
                    self.session_id,
                    payload,
                    turn_id,
                    str(self.workspace) if self.workspace else None,
                ),
            )
            if self.data_only:
                self.db.execute(
                    "UPDATE turns SET data_only=1 WHERE id=?", (cursor.lastrowid,)
                )


def selected_session(home: Path, workspace: Path) -> str | None:
    """Do not guess a last human session from task activity or legacy unscoped turns."""
    with _reader(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='active_sessions'"
            ).fetchone()
        ):
            return None
        row = db.execute(
            "SELECT session_id FROM active_sessions WHERE workspace=?",
            (str(workspace.resolve()),),
        ).fetchone()
        return row[0] if row else None


def select_session(db: sqlite3.Connection, workspace: Path, session_id: str) -> None:
    with write_transaction(db):
        require_chat_session(db, session_id, workspace)
        db.execute(
            """INSERT INTO active_sessions(workspace,session_id) VALUES(?,?)
            ON CONFLICT(workspace) DO UPDATE SET session_id=excluded.session_id""",
            (str(workspace.resolve()), session_id),
        )
