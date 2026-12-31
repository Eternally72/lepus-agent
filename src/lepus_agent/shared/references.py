"""Reference text and its exact sources travel together until budget selection."""

from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class MemoryReference:
    content: str = field(repr=False)
    level: str
    sources: tuple[tuple[str, int], ...] = ()
    key: str = ""
    quotes: tuple[tuple[int, str], ...] = field(default=(), repr=False, kw_only=True)
    # Optional rendering of the same evidence. Never shorten the fact itself.
    compact: str | None = field(default=None, repr=False, kw_only=True)
    compact_quotes: tuple[tuple[int, str], ...] = field(
        default=(), repr=False, kw_only=True
    )
    background: bool = field(default=False, repr=False, kw_only=True)

    def metadata(self) -> dict:
        return {"level": self.level, "sources": self.sources, "key": self.key}

    def rendered(self, content: str) -> MemoryReference:
        """A shortened index can only attribute preferences it actually displayed."""
        if content == self.content:
            return self
        return replace(self, content=content, compact=None, quotes=self.compact_quotes)
