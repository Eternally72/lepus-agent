"""Frozen per-turn settings. Retrieval never reads process configuration."""

from collections.abc import Mapping
from dataclasses import dataclass, fields


def graph_mode(graph: bool | str) -> str:
    if type(graph) is bool:
        return "on" if graph else "off"
    if graph not in ("off", "on", "auto"):
        raise ValueError("LEPUS_MEMORY_GRAPH_MODE 应为 off、on 或 auto")
    return graph


def _switch(name: str, value: str) -> bool:
    value = value.strip().lower()
    if value not in ("true", "false"):
        raise ValueError(f"{name} 应为 true 或 false")
    return value == "true"


def _checked(name: str, value: int, maximum: int, minimum: int = 1) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(
            f"LEPUS_MEMORY_{name.upper()} 应为 {minimum}～{maximum} 的整数"
        )


def _options(cls, values: Mapping[str, str | None], prefix: str = "") -> dict:
    options = {}
    for field in fields(cls):
        name = f"LEPUS_MEMORY_{prefix}{field.name.upper()}"
        value = values.get(name)
        if value is not None:
            if type(field.default) is bool:
                options[field.name] = _switch(name, value)
                continue
            try:
                options[field.name] = type(field.default)(value)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"请检查 {name} 的数值") from exc
    return options


@dataclass(frozen=True)
class ExtractionConfig:
    """Per-attempt limits for memory extraction."""

    timeout: float = 25.0
    max_retries: int = 1
    retry_delay: float = 2.0
    max_chars: int = 8000
    max_candidates: int = 3
    economy: bool = False
    format: str = "text"

    def __post_init__(self):
        if self.format not in ("text", "json_object", "json_schema"):
            raise ValueError(
                "LEPUS_MEMORY_EXTRACTION_FORMAT 应为 text、json_object 或 json_schema"
            )
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= 120:
            raise ValueError("LEPUS_MEMORY_EXTRACTION_TIMEOUT 须大于 0 且不超过 120 秒")
        if (
            type(self.retry_delay) not in (int, float)
            or not 0 <= self.retry_delay <= 30
        ):
            raise ValueError("LEPUS_MEMORY_EXTRACTION_RETRY_DELAY 应为 0～30 秒")
        _checked("extraction_max_retries", self.max_retries, 3, 0)
        _checked("extraction_max_candidates", self.max_candidates, 10)
        _checked("extraction_max_chars", self.max_chars, 32000)
        if type(self.economy) is not bool:
            raise ValueError("LEPUS_MEMORY_EXTRACTION_ECONOMY 应为 true 或 false")

    @classmethod
    def from_values(cls, values: Mapping[str, str | None]) -> ExtractionConfig:
        return cls(**_options(cls, values, "EXTRACTION_"))


@dataclass(frozen=True)
class RetrievalConfig:
    candidate_limit: int = 20
    recall_limit: int = 8
    max_sources: int = 8
    graph_seeds: int = 5
    graph_hops: int = 2
    graph_neighbors: int = 5
    graph_timeout_ms: int = 100
    graph_weight: float = 0.5
    freshness_weight: float = 0.35
    importance_weight: float = 0.30
    confidence_weight: float = 0.20
    half_life_plan: int = 30
    half_life_fact: int = 180
    half_life_decision: int = 365
    half_life_constraint: int = 365
    half_life_preference: int = 365
    graph_max_sources: int = 3
    diversity_enabled: bool = False
    max_per_session: int = 2
    diversity_keep_top: int = 1
    semantic: bool = True
    raw_recall: bool = True
    rerank: bool = False
    wide_recall: bool = False

    def semantic_floor(self, *, advice: bool, raw: bool = False) -> float:
        if self.wide_recall:
            return 0.25
        if raw:
            return 0.40 if advice else 0.55
        return 0.30 if advice else 0.45

    def __post_init__(self):
        _checked("candidate_limit", self.candidate_limit, 1000)
        _checked("recall_limit", self.recall_limit, 100)
        _checked("max_sources", self.max_sources, 100)
        _checked("graph_seeds", self.graph_seeds, 100)
        _checked("graph_hops", self.graph_hops, 5)
        _checked("graph_neighbors", self.graph_neighbors, 50)
        _checked("graph_timeout_ms", self.graph_timeout_ms, 5000)
        _checked("graph_max_sources", self.graph_max_sources, 100, 0)
        _checked("max_per_session", self.max_per_session, 100)
        _checked("diversity_keep_top", self.diversity_keep_top, 100)
        if type(self.semantic) is not bool:
            raise ValueError("LEPUS_MEMORY_SEMANTIC 应为 true 或 false")
        if type(self.rerank) is not bool:
            raise ValueError("LEPUS_MEMORY_RERANK 应为 true 或 false")
        if type(self.wide_recall) is not bool:
            raise ValueError("LEPUS_MEMORY_WIDE_RECALL 应为 true 或 false")
        if type(self.raw_recall) is not bool:
            raise ValueError("LEPUS_MEMORY_RAW_RECALL 应为 true 或 false")
        if type(self.diversity_enabled) is not bool:
            raise ValueError("LEPUS_MEMORY_DIVERSITY_ENABLED 应为 true 或 false")
        for name in ("freshness_weight", "importance_weight", "confidence_weight"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError(f"LEPUS_MEMORY_{name.upper()} 应为 0～1 的有限数值")
        if (
            self.freshness_weight
            + (self.importance_weight + self.confidence_weight) / 2
            > 1
        ):
            raise ValueError("生命周期权重组合会产生负倍率，请调低权重")
        for kind in ("fact", "plan", "decision", "constraint", "preference"):
            name = "half_life_" + kind
            _checked(name, getattr(self, name), 36500)
        weight = self.graph_weight
        if type(weight) not in (int, float) or not 0 <= weight <= 1000:
            raise ValueError("LEPUS_MEMORY_GRAPH_WEIGHT 应为 0～1000 的有限数值")

    @classmethod
    def from_values(cls, values: Mapping[str, str | None]) -> RetrievalConfig:
        return cls(**_options(cls, values))


@dataclass(frozen=True)
class MemoryPolicy:
    read: str = "auto"
    write: str = "explicit"
    graph: bool | str = False
    lifecycle: bool = True
    retrieval: RetrievalConfig = RetrievalConfig()
    topics: bool = True
    domains: bool = True
    profiles: bool = True
    extraction: ExtractionConfig = ExtractionConfig()
    cache_history: bool = False
    architecture: str = "legacy"

    def __post_init__(self):
        if self.architecture not in ("legacy", "session"):
            raise ValueError("LEPUS_MEMORY_ARCHITECTURE 应为 session 或 legacy")
        if self.read not in ("auto", "manual", "off"):
            raise ValueError("LEPUS_MEMORY_READ 应为 auto、manual 或 off")
        if self.write not in ("auto", "explicit", "review", "off"):
            raise ValueError("LEPUS_MEMORY_WRITE 应为 auto、explicit、review 或 off")
        if self.write == "auto" and self.architecture != "session":
            raise ValueError("自动写入需要 session 记忆架构")
        mode = graph_mode(self.graph)
        # Preserve the boolean contract for callers that test policy.graph.
        if mode != "auto":
            object.__setattr__(self, "graph", mode == "on")
        for name in ("lifecycle", "topics", "domains", "profiles", "cache_history"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"LEPUS_MEMORY_{name.upper()} 应为 true 或 false")
        if not isinstance(self.extraction, ExtractionConfig):
            raise TypeError("extraction 应为 ExtractionConfig")
        if not isinstance(self.retrieval, RetrievalConfig):
            raise TypeError("retrieval 应为 RetrievalConfig")

    @property
    def graph_mode(self) -> str:
        return graph_mode(self.graph)

    @property
    def profile_level(self) -> str:
        return "L2" if self.architecture == "session" else "L3"

    @property
    def retrieval_graph(self) -> bool | str:
        # Session mode expands only active typed references, never legacy alias edges.
        return False if self.architecture == "session" else self.graph

    @property
    def collects_sessions(self) -> bool:
        return (
            self.architecture == "session"
            and self.write in ("auto", "review")
            and self.read != "off"
        )

    def can_extract(self, permissions: Mapping[str, str]) -> bool:
        return self.write in ("auto", "review") and all(
            permissions.get(name) != "deny" for name in ("memory", "memory_write")
        )

    def can_index_questions(self, permissions: Mapping[str, str]) -> bool:
        return (
            self.architecture == "session"
            and self.read == "auto"
            and self.write == "auto"
            and self.retrieval.raw_recall
            and all(
                permissions.get(name, "allow") == "allow"
                for name in ("memory", "memory_write", "memory_search")
            )
        )

    @classmethod
    def from_values(
        cls, values: Mapping[str, str | None], *, terminal: bool = False
    ) -> MemoryPolicy:
        def switch(name: str, default: str = "true") -> bool:
            return _switch(name, values.get(name) or default)

        architecture = values.get("LEPUS_MEMORY_ARCHITECTURE") or (
            "session"
            if terminal or values.get("LEPUS_MEMORY_WRITE") == "auto"
            else "legacy"
        )
        mode = (values.get("LEPUS_MEMORY_GRAPH_MODE") or "").strip().lower()
        if (
            not mode
            and architecture == "session"
            and not values.get("LEPUS_MEMORY_GRAPH")
        ):
            mode = "auto"
        return cls(
            values.get("LEPUS_MEMORY_READ") or "auto",
            values.get("LEPUS_MEMORY_WRITE")
            or ("auto" if terminal and architecture == "session" else "explicit"),
            mode or switch("LEPUS_MEMORY_GRAPH", "false"),
            switch("LEPUS_MEMORY_LIFECYCLE"),
            retrieval=RetrievalConfig.from_values(values),
            topics=switch("LEPUS_MEMORY_TOPICS"),
            domains=switch("LEPUS_MEMORY_DOMAINS"),
            profiles=switch("LEPUS_MEMORY_PROFILES"),
            extraction=ExtractionConfig.from_values(values),
            architecture=architecture,
            cache_history=switch("LEPUS_MEMORY_CACHE_HISTORY", "false"),
        )


DEFAULT_POLICY = MemoryPolicy()
