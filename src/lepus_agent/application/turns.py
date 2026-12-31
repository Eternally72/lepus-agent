"""Capture one turn's inputs and publish events only after durable writes."""

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING
from uuid import uuid4

from lepus_agent.events import RunEvent, RunEvents
from lepus_agent.learning.lineage import (
    Citation,
    ReplaySources,
    capture_replay,
    cited_versions,
    quoted_summaries,
)
from lepus_agent.learning.sources import sensitive
from lepus_agent.memory.privacy import session_collection
from lepus_agent.provider.base import Message
from lepus_agent.sessions.execution import Execution
from lepus_agent.sessions.history import REPLAY_TURNS
from lepus_agent.sessions.summary import summarize_prefix
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tasks.history import current_verification
from lepus_agent.tasks.verification import Verification, completion_outcome
from lepus_agent.tools.memory import chat_history

from .session import AgentSession

if TYPE_CHECKING:
    from lepus_agent.core.loop import TurnResult
    from lepus_agent.memory.engine import MemoryEngine

logger = logging.getLogger(__name__)


class TurnRecorder:
    def __init__(
        self,
        session: AgentSession,
        *,
        track_sources: bool,
        select_session: bool = False,
        on_event: Callable[[RunEvent], None] | None = None,
        turn_id: str | None = None,
    ):
        self.session = session
        self.track_sources = track_sources
        self.select_session = select_session
        self.on_event = on_event
        self.turn_id = turn_id or uuid4().hex
        self._sources = ReplaySources()

    def start(
        self, *, initial_prompt: str | None = None, resume: bool = False
    ) -> RunEvents:
        events = RunEvents(self.session.session_id, self.turn_id, self._publish)
        if resume:
            events.emit("task.resumed")
        else:
            self._publish(
                RunEvent("turn.started", events.session_id, self.turn_id),
                initial_prompt=initial_prompt,
            )
        return events

    def execution(self, prompt: str, resume: bool) -> Execution | None:
        s = self.session
        if (
            sensitive(prompt)
            or session_collection(s.db, s.workspace, s.session_id) != "on"
        ):
            return None
        n = s.db.execute(
            "SELECT max(attempt) FROM execution_evidence WHERE turn_id=?",
            (self.turn_id,),
        ).fetchone()[0]
        if resume and not n:
            return None
        log = Execution(
            s.db, str(s.workspace), s.session_id, self.turn_id, (n or 0) + 1
        )
        log.add(
            "user" if not resume else "status",
            content=None if resume else prompt,
            status="task.resumed" if resume else "turn.started",
        )
        return log

    def tool_event_id(self) -> int:
        """The serial executor commits tool.started before entering the handler."""
        row = self.session.db.execute(
            """SELECT e.id FROM task_checkpoints t JOIN run_events e ON e.id=t.last_event
               WHERE t.turn_id=? AND t.status='running' AND e.kind='tool.started'""",
            (self.turn_id,),
        ).fetchone()
        if row is None:
            raise ValueError("缺少本次工具执行的检查点")
        return row[0]

    def history(self) -> list[Message]:
        """Read history and sources from the same snapshot before the model await."""
        session = self.session
        if not self.track_sources:
            return chat_history(session.load())
        with new_transaction(session.db, write=False):
            messages = session.load()
            if messages:
                self._sources = capture_replay(
                    session.db, session.session_id, session.workspace, REPLAY_TURNS
                )
            return chat_history(messages)

    def summary(self, count: int) -> str:
        return summarize_prefix(self.session, count)

    def verification(self) -> Verification:
        return current_verification(self.session.db, self.turn_id)

    def complete(
        self,
        prompt: str,
        result: TurnResult,
        memory: MemoryEngine,
        *,
        exclusion: tuple[int, int] | None = None,
        enqueue_at: float | None = None,
        raw_allowed: bool = False,
    ) -> None:
        citations = (
            cited_versions(
                prompt,
                result.answer,
                retrieved=(),
                replay=self._sources.inputs(result.replayed_turns),
            )
            if self.track_sources
            else ()
        )
        outcome = completion_outcome(result.verification, result.unmet)
        self._publish(
            RunEvent(
                "turn.completed",
                self.session.session_id,
                self.turn_id,
                detail=None if outcome == "answered" else outcome,
            ),
            result.messages,
            citations=citations,
            exclusion=exclusion,
            enqueue_at=enqueue_at,
            raw_allowed=raw_allowed,
            summaries=quoted_summaries(
                [*memory.quotes, *self._sources.summary_quotes(result.replayed_turns)],
                result.answer,
            ),
            repeated_turn_ids=self._sources.repeated_answers(
                result.replayed_turns, prompt, result.answer
            ),
        )

    def _publish(
        self,
        event: RunEvent,
        messages: Sequence[Message] | None = None,
        *,
        citations: Sequence[Citation] = (),
        repeated_turn_ids: Sequence[str] = (),
        initial_prompt: str | None = None,
        exclusion: tuple[int, int] | None = None,
        enqueue_at: float | None = None,
        summaries: Sequence[int] = (),
        raw_allowed: bool = False,
    ) -> None:
        if not self.session.record_event(
            event,
            messages,
            citations=citations,
            repeated_turn_ids=repeated_turn_ids,
            initial_prompt=initial_prompt,
            exclusion=exclusion,
            select=self.select_session,
            summary_quotes=summaries,
            raw_allowed=raw_allowed,
            enqueue_at=enqueue_at,
        ):
            return
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                logger.exception("运行事件监听器出错")
