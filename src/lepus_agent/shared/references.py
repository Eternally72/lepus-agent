"""Reference text and its exact sources travel together until budget selection."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class MemoryReference:
    content: str = field(repr=False)
    level: str
    sources: tuple[tuple[str, int], ...] = ()
    key: str = ""

    def metadata(self) -> dict:
        return {"level": self.level, "sources": self.sources, "key": self.key}
