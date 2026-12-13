from collections.abc import Callable
from dataclasses import dataclass, field
from time import time


@dataclass(frozen=True)
class RunEvent:
    kind: str
    session_id: str
    turn_id: str
    step: int | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    detail: str | None = None
    timestamp: float = field(default_factory=time)
    skill_id: int | None = None
    skill_version: int | None = None
    skill_trigger: str | None = None


@dataclass(frozen=True)
class RunEvents:
    session_id: str = ""
    turn_id: str = ""
    sink: Callable[[RunEvent], None] | None = None

    def emit(
        self,
        kind: str,
        *,
        step: int | None = None,
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        detail: str | None = None,
        skill_id: int | None = None,
        skill_version: int | None = None,
        skill_trigger: str | None = None,
    ) -> None:
        if self.sink is not None:
            self.sink(
                RunEvent(
                    kind,
                    self.session_id,
                    self.turn_id,
                    step,
                    tool_name,
                    tool_call_id,
                    detail,
                    skill_id=skill_id,
                    skill_version=skill_version,
                    skill_trigger=skill_trigger,
                )
            )


NO_EVENTS = RunEvents()
