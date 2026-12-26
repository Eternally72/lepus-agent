"""Proposed change bound to specific memory versions."""

from dataclasses import dataclass

from .store import Memory


@dataclass(frozen=True)
class Decision:
    action: str = "add"
    targets: tuple[Memory, ...] = ()

    @property
    def versions(self) -> tuple[tuple[str, int], ...]:
        return tuple((m.id, m.version) for m in self.targets)
