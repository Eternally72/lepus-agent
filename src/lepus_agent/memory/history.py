import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from filelock import FileLock, Timeout

from lepus_agent.events import RunEvent
from lepus_agent.provider.base import AssistantMessage, Message, TextMessage
from lepus_agent.tools.base import ToolCall, ToolResult

REPLAY_TURNS = 20


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    title: str
    turns: int


@contextmanager
def _reader(home: Path) -> Iterator[sqlite3.Connection | None]:
    """Browse committed turns without acquiring a writer's session lock."""
    path = home / "state.db"
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'"
        ).fetchone()
        yield db if exists else None


def list_sessions(home: Path) -> list[SessionSummary]:
    """List completed conversations, newest first, without creating a profile."""
    with _reader(home) as db:
        if db is None:
            return []
        rows = db.execute("""
            SELECT s.session_id, substr(json_extract(t.messages, '$[0].content'), 1, 80), s.turns
            FROM (
                SELECT session_id, MIN(id) AS first_id, MAX(id) AS last_id, COUNT(*) AS turns
                FROM turns GROUP BY session_id
            ) AS s JOIN turns AS t ON t.id = s.first_id
            ORDER BY s.last_id DESC
        """)
        return [
            SessionSummary(sid, " ".join((title or "").split()), count)
            for sid, title, count in rows
        ]


def _load(db: sqlite3.Connection, session_id: str) -> list[Message]:
    rows = db.execute(
        "SELECT messages FROM turns WHERE session_id = ? ORDER BY id DESC LIMIT ?",
        (session_id, REPLAY_TURNS),
    ).fetchall()
    return [_decode(item) for (turn,) in reversed(rows) for item in json.loads(turn)]


def read_history(home: Path, session_id: str) -> list[Message]:
    with _reader(home) as db:
        return _load(db, session_id) if db is not None else []


def _encode(message: Message) -> dict:
    if isinstance(message, TextMessage):
        return asdict(message)
    role = "assistant" if isinstance(message, AssistantMessage) else "tool"
    return {"role": role, **asdict(message)}


def _decode(row: dict) -> Message:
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
    def __init__(self, db: sqlite3.Connection, session_id: str):
        self.db = db
        self.session_id = session_id
        db.execute("""
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, messages TEXT NOT NULL
            )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS turns_by_session ON turns(session_id, id)"
        )
        db.execute("""
            CREATE TABLE IF NOT EXISTS run_events (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                kind TEXT NOT NULL, timestamp REAL NOT NULL, step INTEGER,
                tool_name TEXT, tool_call_id TEXT, detail TEXT
            )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS events_by_session ON run_events(session_id, id)"
        )

    def load(self) -> list[Message]:
        return _load(self.db, self.session_id)

    def _insert_turn(self, messages: Sequence[Message]) -> None:
        payload = json.dumps(
            [_encode(message) for message in messages], ensure_ascii=False
        )
        self.db.execute(
            "INSERT INTO turns(session_id, messages) VALUES (?, ?)",
            (self.session_id, payload),
        )

    def append_turn(self, messages: Sequence[Message]) -> None:
        with self.db:
            self._insert_turn(messages)

    def record_event(
        self, event: RunEvent, completed_turn: Sequence[Message] | None = None
    ) -> None:
        with self.db:
            if completed_turn is not None:
                self._insert_turn(completed_turn)
            self.db.execute(
                """
                INSERT INTO run_events(session_id, turn_id, kind, timestamp, step, tool_name, tool_call_id, detail)
                VALUES (:session_id, :turn_id, :kind, :timestamp, :step, :tool_name, :tool_call_id, :detail)
            """,
                asdict(event),
            )


@contextmanager
def open_session(home: Path, session_id: str) -> Iterator[SessionHistory]:
    if not session_id.strip():
        raise ValueError("会话名称不能为空")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = home / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    lock = FileLock(locks / f"{uuid5(NAMESPACE_URL, session_id).hex}.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout as exc:
        raise ValueError("该会话正在运行，请在完成后续聊") from exc
    try:
        with closing(sqlite3.connect(home / "state.db")) as db:
            yield SessionHistory(db, session_id)
    finally:
        lock.release()
