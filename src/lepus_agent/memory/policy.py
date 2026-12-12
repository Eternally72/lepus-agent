from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryPolicy:
    read: str = "auto"
    write: str = "explicit"
    graph: bool = False

    def __post_init__(self):
        if self.read not in ("auto", "manual", "off"):
            raise ValueError("LEPUS_MEMORY_READ 应为 auto、manual 或 off")
        if self.write not in ("explicit", "review", "off"):
            raise ValueError("LEPUS_MEMORY_WRITE 应为 explicit、review 或 off")
        if type(self.graph) is not bool:
            raise ValueError("LEPUS_MEMORY_GRAPH 应为 true 或 false")

    @classmethod
    def from_values(cls, values: Mapping[str, str | None]) -> MemoryPolicy:
        graph = (values.get("LEPUS_MEMORY_GRAPH") or "false").strip().lower()
        if graph not in ("true", "false"):
            raise ValueError("LEPUS_MEMORY_GRAPH 应为 true 或 false")
        return cls(
            values.get("LEPUS_MEMORY_READ") or "auto",
            values.get("LEPUS_MEMORY_WRITE") or "explicit",
            graph == "true",
        )


DEFAULT_POLICY = MemoryPolicy()
