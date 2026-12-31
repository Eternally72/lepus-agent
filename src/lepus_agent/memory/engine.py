"""Select live session summaries and hand-written notes for a single turn."""

import logging
import sqlite3
from collections.abc import Sequence
from pathlib import Path

from lepus_agent.shared.references import MemoryReference
from lepus_agent.tracing import Observer, Trace, trace_for

from .notes import MemoryStore
from .policy import MemoryPolicy
from .session_index import IndexPlan, SessionSummary, revisions_exist

logger = logging.getLogger(__name__)


class MemoryEngine:
    def __init__(
        self,
        db: sqlite3.Connection,
        home: Path,
        workspace: Path,
        turn_id: str,
        policy: MemoryPolicy,
        *,
        session_id: str | None = None,
        on_trace: Observer | Trace | None = None,
    ):
        self.db = db
        self.workspace = str(workspace.resolve())
        self.policy = policy
        self.session_id = session_id
        self.trace = trace_for(on_trace, turn_id)
        self.notes = MemoryStore(home / "memories")
        self.fixed: dict[str, str] = {}
        self.planned: list[dict] = []
        self.index = IndexPlan()
        self.lookups: set[int] = set()
        self.note_reads: dict[str, str] = {}
        self.quotes: set[tuple[int, str]] = set()
        self.superseded_notes: set[str] = set()

    def prepare(self, prompt: str) -> None:
        self.fixed.clear()
        self.planned.clear()
        self.quotes.clear()
        self.lookups.clear()
        self.note_reads.clear()
        self.superseded_notes.clear()
        self.index = IndexPlan()
        if self.policy.read != "auto":
            return
        with self.trace.span("memory.fixed"):
            for target in ("user", "memory"):
                text = self.notes.read(target, bounded=True)
                if text:
                    self.fixed[target] = text
        try:
            self.index = IndexPlan.prepare(
                self.db,
                self.workspace,
                prompt,
                self.session_id,
                self.policy.retrieval.max_sources,
                profiles=self.policy.profiles,
            )
            if self.trace:
                if self.index.headings:
                    self.planned.append(
                        MemoryReference("", "index", key="memory_summary").metadata()
                    )
                self.planned.extend(
                    MemoryReference("", "summary", key=str(key)).metadata()
                    for key in self.index.details
                )
        except sqlite3.OperationalError:
            logger.warning("会话索引暂不可用，本轮只读手写笔记")
            self.index = IndexPlan()

    async def prepare_turn(self, prompt: str) -> None:
        """Public async entry point, using the same connection as the agent."""
        self.prepare(prompt)

    def read_note(self, target: str) -> str:
        text = self.notes.read(target, bounded=True)
        self.note_reads.setdefault(target, text)
        return text

    def edit_note(
        self, target: str, action: str, content: str = "", old_text: str = ""
    ) -> str:
        """Consume the prior read only after our approved edit succeeded under the lock."""
        expected = self.note_reads.get(target, self.fixed.get(target))
        result = self.notes.update(target, action, content, old_text, expected=expected)
        if previous := self.note_reads.pop(target, None):
            self.superseded_notes.add(previous)
        if old_text:
            self.superseded_notes.add(old_text)
        self.fixed.pop(target, None)
        return result

    def track_search(self, items: Sequence[SessionSummary]) -> None:
        for item in items:
            self.lookups.add(item.id)
            if item.summary:
                self.quotes.add((item.id, item.summary))
            elif self.policy.profiles and item.takeaway:
                self.quotes.add((item.id, item.takeaway))

    def track_injected(self, refs: Sequence[MemoryReference]) -> None:
        # Tool replies are already in this turn's messages. Fail closed before
        # another request if one was revoked, even in manual retrieval mode.
        if not revisions_exist(self.db, self.workspace, self.lookups) or any(
            self.notes.read(key, bounded=True) != text
            for key, text in self.note_reads.items()
        ):
            raise ValueError("已查阅的记忆发生变化，请重新提问")
        for ref in refs:
            self.quotes.update(ref.quotes)

    def references(self) -> list[str]:
        return [r.content for r in self.context_references()]

    def _summary_references(self) -> list[MemoryReference]:
        return self.index.references(
            self.db, self.workspace, profiles=self.policy.profiles
        )

    def context_references(self) -> list[MemoryReference]:
        """Recheck pinned revisions and manual files before every model request."""
        if self.policy.read != "auto":
            return []
        with self.trace.span("memory.references") as info:
            result = [
                MemoryReference(
                    f"## {self.notes.targets[key][0]}\n{text}", "fixed", key=key
                )
                for key, text in self.fixed.items()
                if text == self.notes.read(key, bounded=True)
            ]
            try:
                result.extend(self._summary_references())
            except sqlite3.OperationalError:
                info["fallback"] = "unavailable"
                logger.warning("会话索引复核失败，跳过本轮摘要")
            if self.trace:
                info["selected"] = [r.metadata() for r in result]
            return result
