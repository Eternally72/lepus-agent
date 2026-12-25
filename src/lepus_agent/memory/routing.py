"""Choose one bounded user-memory lookup. Dialogue benchmarks keep their own routing."""

import re
from dataclasses import dataclass

from .choices import explains_choice, motivation
from .claims import identify
from .grounding import DetailRequest
from .identifiers import asset_numbers, record_text, repair_target
from .store import Memory
from .temporal import EventWindow, StateAt


def _mentions(subject: str, item: Memory) -> bool:
    text = record_text(item)
    if subject in text:
        return True
    # A verbatim name such as “叫云窗的书店” can be queried as “云窗书店”.
    for match in re.finditer(r"(?:名为|叫做?)([\w.-]{2,30}?)的", text):
        suffix = subject.removeprefix(match[1])
        if suffix and suffix != subject and text.startswith(suffix, match.end()):
            return True
    return False


@dataclass(frozen=True)
class ReadFocus:
    state: StateAt | None = None
    events: EventWindow | None = None
    detail: DetailRequest | None = None
    choice: tuple[str, str] | None = None
    asset: str | None = None

    @classmethod
    def parse(cls, query: str, now: float) -> ReadFocus:
        if state := StateAt.parse(query, now):
            return cls(state=state)
        if events := EventWindow.parse(query, now):
            return cls(events=events)
        return cls(
            detail=DetailRequest.parse(query),
            choice=motivation(query),
            asset=repair_target(query),
        )

    @property
    def focused(self) -> bool:
        return bool(self.events or self.state or self.detail or self.choice)

    def exclusion(
        self, m: Memory, *, linked: bool = False, verbatim: bool = False
    ) -> str | None:
        if (
            self.asset
            and not linked
            and m.kind in ("event", "experience", "plan")
            and (numbers := asset_numbers(m.content))
            and self.asset not in numbers
        ):
            return "identifier_mismatch"
        if self.choice and not explains_choice(m, self.choice, verbatim=verbatim):
            return "choice_mismatch"
        if self.events and not self.events.accepts(
            self.events.start if m.rowid in self.events.spanning else m.occurred_at,
            m.kind,
        ):
            return "event_mismatch"
        if self.state:
            if m.kind in (
                "event",
                "experience",
                "plan",
            ) or self.state.subject not in record_text(m):
                return "state_mismatch"
            claim = identify(m.content, m.content)
            if (
                claim
                and self.state.subject != claim.entity.casefold()
                and self.state.subject not in m.aliases
            ):
                return "entity_mismatch"
        # A linked reason need not repeat the action verbatim. A request
        # for a quote (no fields) still requires the original subject.
        if (
            self.detail
            and not (linked and self.detail.fields)
            and not _mentions(self.detail.subject, m)
        ):
            return "entity_mismatch"
        return None
