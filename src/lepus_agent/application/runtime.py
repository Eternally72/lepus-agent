"""Open resources for an application session."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lepus_agent.sessions.locks import session_lock
from lepus_agent.skills.publication import clean_forgotten

from .migrations import open_state
from .session import AgentSession


@contextmanager
def open_session(
    home: Path, session_id: str, workspace: Path | None = None
) -> Iterator[AgentSession]:
    with session_lock(home, session_id, workspace), open_state(home) as db:
        clean_forgotten(db)
        yield AgentSession(db, session_id, workspace)
