import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from filelock import FileLock, Timeout

from lepus_agent.events import RunEvent
from lepus_agent.memory.schema import migrate
from lepus_agent.provider.base import (
    AssistantMessage,
    Message,
    TextMessage,
    replay_fields,
)
from lepus_agent.skills.publication import clean_forgotten
from lepus_agent.skills.usage import record_usage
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


def list_sessions(home: Path, workspace: Path | None = None) -> list[SessionSummary]:
    """List completed conversations, newest first, without creating a profile."""
    with _reader(home) as db:
        if db is None:
            return []
        scope, params = _scope(db, workspace)
        rows = db.execute(
            f"""
            SELECT s.session_id, substr(json_extract(t.messages, '$[0].content'), 1, 80), s.turns
            FROM (
                SELECT session_id, MIN(id) AS first_id, MAX(id) AS last_id, COUNT(*) AS turns
                FROM turns WHERE 1 {scope} GROUP BY session_id
            ) AS s JOIN turns AS t ON t.id = s.first_id
            ORDER BY s.last_id DESC
        """,
            params,
        )
        return [
            SessionSummary(sid, " ".join((title or "").split()), count)
            for sid, title, count in rows
        ]


def _load(
    db: sqlite3.Connection, session_id: str, workspace: Path | None
) -> list[Message]:
    scope, params = _scope(db, workspace)
    rows = db.execute(
        f"SELECT messages FROM turns WHERE session_id = ? {scope} ORDER BY id DESC LIMIT ?",
        (session_id, *params, REPLAY_TURNS),
    ).fetchall()
    return [_decode(item) for (turn,) in reversed(rows) for item in json.loads(turn)]


def read_history(
    home: Path, session_id: str, workspace: Path | None = None
) -> list[Message]:
    with _reader(home) as db:
        return _load(db, session_id, workspace) if db is not None else []


def _encode(message: Message) -> dict:
    if isinstance(message, TextMessage):
        return asdict(message)
    role = "assistant" if isinstance(message, AssistantMessage) else "tool"
    return {"role": role, **replay_fields(message)}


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
    def __init__(
        self, db: sqlite3.Connection, session_id: str, workspace: Path | None = None
    ):
        self.db = db
        self.session_id = session_id
        self.workspace = workspace.resolve() if workspace else None
        db.execute("""
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, messages TEXT NOT NULL
            )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS turns_by_session ON turns(session_id, id)"
        )
        migrate(db)
        self._scoped_events = db.execute("PRAGMA user_version").fetchone()[0] >= 27

    def load(self) -> list[Message]:
        return _load(self.db, self.session_id, self.workspace)

    def replay_inputs(self, count: int) -> list[tuple[str | None, int | None, str]]:
        """Only the raw, replayed suffix can contribute prior version references."""
        if not count or self.workspace is None:
            return []
        return self.db.execute(
            """WITH recent AS (
                 SELECT turn_id FROM turns WHERE session_id=? AND (workspace=? OR workspace IS NULL)
                 ORDER BY id DESC LIMIT ?
               ), inputs AS (
                 SELECT turn_id,version_id FROM recent JOIN skill_memory_inputs USING(turn_id)
                 UNION SELECT turn_id,version_id FROM recent JOIN memory_sources USING(turn_id)
                 UNION SELECT turn_id,NULL FROM recent JOIN memory_forgotten USING(turn_id)
               )
               SELECT DISTINCT v.memory_id,v.version,
                      coalesce(v.content,json_extract(t.messages,'$[#-1].content'))
               FROM inputs i JOIN turns t USING(turn_id)
               LEFT JOIN memory_versions v ON v.id=i.version_id
               WHERE t.workspace=?""",
            (
                self.session_id,
                str(self.workspace),
                min(count, REPLAY_TURNS),
                str(self.workspace),
            ),
        ).fetchall()

    def _insert_turn(
        self, messages: Sequence[Message], turn_id: str | None = None
    ) -> None:
        payload = json.dumps(
            [_encode(message) for message in messages], ensure_ascii=False
        )
        self.db.execute(
            "INSERT INTO turns(session_id, messages, turn_id, workspace) VALUES (?, ?, ?, ?)",
            (
                self.session_id,
                payload,
                turn_id,
                str(self.workspace) if self.workspace else None,
            ),
        )

    def append_turn(self, messages: Sequence[Message]) -> None:
        with self.db:
            self._insert_turn(messages)

    def record_event(
        self,
        event: RunEvent,
        completed_turn: Sequence[Message] | None = None,
        *,
        citations: Sequence[tuple[str | None, int | None]] = (),
    ) -> bool:
        """Commit a transition, its usage record and any completed turn together."""
        with self.db:
            inserted = self.db.execute(
                """
                INSERT INTO run_events(session_id,turn_id,kind,timestamp,step,tool_name,
                                       tool_call_id,detail,skill_id,skill_version,skill_trigger)
                SELECT :session_id,:turn_id,:kind,:timestamp,:step,:tool_name,
                       :tool_call_id,:detail,:skill_id,:skill_version,:skill_trigger
                WHERE NOT EXISTS (
                    SELECT 1 FROM run_events WHERE turn_id=:turn_id AND kind=:kind
                    AND (:kind LIKE 'skill.%' OR (step IS :step AND tool_call_id IS :tool_call_id))
                )
            """,
                asdict(event),
            )
            if not inserted.rowcount:
                return False
            if (
                self._scoped_events
                and self.workspace is not None
                and event.kind in ("turn.completed", "turn.failed", "turn.cancelled")
            ):
                self.db.execute(
                    "UPDATE run_events SET workspace=? WHERE id=?",
                    (str(self.workspace), inserted.lastrowid),
                )
            if completed_turn is not None:
                self._insert_turn(completed_turn, event.turn_id)
                if citations:
                    # A source forgotten during the model await must resolve to
                    # NULL, even if SQLite has already reused its integer rowid.
                    self.db.executemany(
                        """INSERT INTO skill_memory_inputs(turn_id,version_id)
                           VALUES(?,(SELECT id FROM memory_versions WHERE memory_id=? AND version=?))""",
                        ((event.turn_id, key, version) for key, version in citations),
                    )
            if self.workspace is not None:
                record_usage(self.db, str(self.workspace), event)
            return True


@contextmanager
def open_session(
    home: Path, session_id: str, workspace: Path | None = None
) -> Iterator[SessionHistory]:
    if not session_id.strip():
        raise ValueError("会话名称不能为空")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = home / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    scope = str(workspace.resolve()) if workspace is not None else None
    key = json.dumps([scope, session_id])
    lock = FileLock(locks / f"{uuid5(NAMESPACE_URL, key).hex}.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout as exc:
        raise ValueError("该会话正在运行，请在完成后续聊") from exc
    try:
        with closing(sqlite3.connect(home / "state.db")) as db:
            history = SessionHistory(db, session_id, workspace)
            clean_forgotten(db)
            yield history
    finally:
        lock.release()
