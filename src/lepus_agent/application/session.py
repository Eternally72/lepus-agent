"""Commit the session event and all dependent records in one transaction."""

from collections.abc import Sequence

from lepus_agent.events import RunEvent
from lepus_agent.learning.lineage import (
    Citation,
    Source,
    bind_citations,
    capture_replay,
)
from lepus_agent.memory.feedback import record_prediction
from lepus_agent.memory.inbox import enqueue
from lepus_agent.memory.privacy import allow_completed_turn
from lepus_agent.memory.retention import cited
from lepus_agent.provider.base import Message
from lepus_agent.sessions.events import append_event
from lepus_agent.sessions.history import REPLAY_TURNS, SessionHistory, select_session
from lepus_agent.skills.usage import record_usage
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tasks.checkpoints import record_checkpoint


class AgentSession(SessionHistory):
    """A conversation with the application projections enabled."""

    # Capture the outcome before a one-turn skip resets to "on".
    collection_allowed = False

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
        exclusion: tuple[int, int] | None = None,
        enqueue_at: float | None = None,
        automatic: bool = False,
        summaries: bool = False,
        raw_allowed: bool = False,
        used: Sequence[Citation] = (),
        prediction: Sequence[tuple[str, int]] = (),
        select: bool = False,
    ) -> bool:
        """Own the commit so a successful insert is safe to publish immediately."""
        with new_transaction(self.db, write=True):
            event_id = append_event(self.db, event, self.workspace)
            if event_id is None:
                return False
            if completed_turn is not None:
                self.append_turn(completed_turn, turn_id=event.turn_id)
                if enqueue_at is not None:
                    self.db.execute(
                        """INSERT INTO execution_evidence(workspace,session_id,turn_id,parent_call,attempt,recorded_at,role,status,redacted)
                        SELECT workspace,session_id,turn_id,'',attempt,?,'status','turn.completed',0 FROM execution_evidence
                        WHERE turn_id=? ORDER BY id DESC LIMIT 1""",
                        (event.timestamp, event.turn_id),
                    )
                bind_citations(self.db, event.turn_id, citations, repeated_turn_ids)
                if select and self.workspace:
                    select_session(self.db, self.workspace, self.session_id)
                self.collection_allowed = (
                    self.workspace is not None
                    and allow_completed_turn(self.db, self.workspace, self.session_id)
                )
                if self.collection_allowed and enqueue_at is not None:
                    if automatic:
                        cited(self.db, self.workspace, used, enqueue_at)
                    if prediction:
                        record_prediction(self.db, event.turn_id, prediction)
                    enqueue(
                        self.db,
                        str(self.workspace),
                        event.turn_id,
                        enqueue_at,
                        automatic=automatic,
                        summaries=summaries,
                        raw_allowed=raw_allowed,
                        exclusion=exclusion,
                    )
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
