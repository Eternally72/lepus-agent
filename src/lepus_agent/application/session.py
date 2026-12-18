"""Bridge session persistence with the existing usage and citation records."""

from collections.abc import Sequence

from lepus_agent.events import RunEvent
from lepus_agent.provider.base import Message
from lepus_agent.sessions.events import insert_event
from lepus_agent.sessions.history import REPLAY_TURNS, SessionHistory
from lepus_agent.skills.usage import record_usage
from lepus_agent.storage.transaction import write_transaction


class AgentSession(SessionHistory):
    """A conversation with the application projections enabled."""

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

    def record_event(
        self,
        event: RunEvent,
        completed_turn: Sequence[Message] | None = None,
        *,
        citations: Sequence[tuple[str | None, int | None]] = (),
    ) -> bool:
        """Commit a transition, its usage record and any completed turn together."""
        with write_transaction(self.db):
            if not insert_event(self.db, event, self.workspace):
                return False
            if completed_turn is not None:
                self.append_turn(completed_turn, turn_id=event.turn_id)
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
