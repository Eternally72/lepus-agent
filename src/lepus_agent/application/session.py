"""Commit the session event and all dependent records in one transaction."""

from collections.abc import Sequence

from lepus_agent.events import RunEvent
from lepus_agent.learning.lineage import (
    Citation,
    Source,
    bind_citations,
    capture_replay,
)
from lepus_agent.provider.base import Message
from lepus_agent.sessions.events import append_event
from lepus_agent.sessions.history import REPLAY_TURNS, SessionHistory
from lepus_agent.skills.usage import record_usage
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tasks.checkpoints import record_checkpoint


class AgentSession(SessionHistory):
    """A conversation with the application projections enabled."""

    def replay_inputs(self, count: int) -> list[Source]:
        """Read current sources for callers outside a running turn."""
        return capture_replay(
            self.db, self.session_id, self.workspace, min(count, REPLAY_TURNS)
        ).inputs(count)

    def record_event(
        self,
        event: RunEvent,
        completed_turn: Sequence[Message] | None = None,
        *,
        citations: Sequence[Citation] = (),
        repeated_turn_ids: Sequence[str] = (),
        initial_prompt: str | None = None,
    ) -> bool:
        """Own the commit so a successful insert is safe to publish immediately."""
        with new_transaction(self.db, write=True):
            event_id = append_event(self.db, event, self.workspace)
            if event_id is None:
                return False
            if completed_turn is not None:
                self.append_turn(completed_turn, turn_id=event.turn_id)
                bind_citations(self.db, event.turn_id, citations, repeated_turn_ids)
            if self.workspace is not None:
                record_usage(self.db, str(self.workspace), event)
                record_checkpoint(
                    self.db,
                    self.workspace,
                    event,
                    event_id,
                    initial_prompt=initial_prompt,
                )
            return True
