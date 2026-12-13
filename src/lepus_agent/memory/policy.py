from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryPolicy:
    read: str = "auto"
    write: str = "explicit"
    graph: bool = False
    lifecycle: bool = True

    def __post_init__(self):
        if self.read not in ("auto", "manual", "off"):
            raise ValueError("LEPUS_MEMORY_READ 应为 auto、manual 或 off")
        if self.write not in ("explicit", "review", "off"):
            raise ValueError("LEPUS_MEMORY_WRITE 应为 explicit、review 或 off")
        if type(self.graph) is not bool:
            raise ValueError("LEPUS_MEMORY_GRAPH 应为 true 或 false")
        if type(self.lifecycle) is not bool:
            raise ValueError("LEPUS_MEMORY_LIFECYCLE 应为 true 或 false")

    @classmethod
    def from_values(cls, values: Mapping[str, str | None]) -> MemoryPolicy:
        def switch(name: str, default: str) -> bool:
            value = (values.get(name) or default).strip().lower()
            if value not in ("true", "false"):
                raise ValueError(f"{name} 应为 true 或 false")
            return value == "true"

        return cls(
            values.get("LEPUS_MEMORY_READ") or "auto",
            values.get("LEPUS_MEMORY_WRITE") or "explicit",
            switch("LEPUS_MEMORY_GRAPH", "false"),
            switch("LEPUS_MEMORY_LIFECYCLE", "true"),
        )


DEFAULT_POLICY = MemoryPolicy()
