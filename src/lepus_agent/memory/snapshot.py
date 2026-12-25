"""Portable JSONL. Only scoped L0 data and relationships cross the file boundary."""

import hashlib
import itertools
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

from lepus_agent.learning.sources import sensitive

from .choices import inference_signal
from .lifecycle import validate_ratings
from .profiles import claim_digest
from .store import (
    COLUMNS,
    KINDS,
    RELATIONS,
    TABLES,
    AtomicStore,
    Memory,
    _validate,
    classify,
)

MAX_BYTES = 16 * 1024 * 1024
_FORMAT = "lepus.memory"
_ID = re.compile("[0-9a-f]{32}")
_SOURCE = re.compile("[0-9a-f]{64}")


def source_ref(turn: str) -> str:
    # Re-exporting an imported turn must not manufacture independent evidence.
    if turn.startswith("import-") and _SOURCE.fullmatch(turn[7:]):
        return turn[7:]
    return hashlib.sha256(turn.encode()).hexdigest()


@dataclass(frozen=True)
class Version:
    id: str
    version: int
    kind: str
    archived: bool
    content: str
    aliases: list[str]
    recorded_at: float
    occurred_at: float | None
    valid_from: float
    valid_until: float | None
    closed_by: str | None
    domain: str
    signal: str
    declared: bool
    sources: list[str]
    importance: float | None = None
    confidence: float | None = None
    confirmed_at: float | None = None

    @property
    def ref(self) -> str:
        return f"{self.id}/{self.version}"

    @classmethod
    def from_memory(cls, m: Memory, sources: list[str]) -> Version:
        return cls(
            m.id,
            m.version,
            m.kind,
            bool(m.archived),
            m.content,
            m.aliases,
            m.recorded_at,
            m.occurred_at,
            m.valid_from,
            m.valid_until,
            m.closed_by,
            m.domain,
            m.signal,
            bool(m.declared),
            sources,
            m.importance,
            m.confidence,
            m.confirmed_at,
        )

    def private(self) -> bool:
        return any(
            sensitive(text)
            for text in (self.content, *self.aliases, self.domain, self.signal)
        )

    def validate(self, declarations: bool) -> None:
        validate_ratings(self.importance, self.confidence)
        if (
            not _ID.fullmatch(self.id)
            or type(self.version) is not int
            or not 1 <= self.version < 2**63 - 1
            or self.kind not in KINDS
            or type(self.archived) is not bool
            or type(self.declared) is not bool
            or self.closed_by not in (None, "corrected", "superseded")
            or not isinstance(self.sources, list)
            or not self.sources
            or not all(_SOURCE.fullmatch(src) for src in self.sources)
            or len(set(self.sources)) != len(self.sources)
        ):
            raise ValueError("无效的记忆标识、类型或来源")
        if _validate(self.content, self.aliases) != (
            self.content,
            self.aliases,
        ) or classify(self.domain, self.signal) != (self.domain, self.signal):
            raise ValueError("无效的正文、标签或分类")
        if self.private():
            raise ValueError("记忆可能含有凭据")
        if self.declared and not (
            declarations and self.kind == "preference" and self.content == self.signal
        ):
            raise ValueError("声明格式无效或未授权")
        for stamp in (
            self.recorded_at,
            self.valid_from,
            self.valid_until,
            self.occurred_at,
            self.confirmed_at,
        ):
            if stamp is not None:
                if type(stamp) not in (float, int):
                    raise ValueError("时间格式无效")
                datetime.fromtimestamp(stamp, UTC)
        if (
            self.recorded_at is None
            or self.valid_from is None
            or (self.confirmed_at is not None and self.confirmed_at < self.recorded_at)
            or (self.valid_until is not None and self.valid_until <= self.valid_from)
        ):
            raise ValueError("有效区间无效")


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    relation: str


@dataclass
class Snapshot:
    records: dict[str, list[Version]]
    edges: list[Edge]
    history: bool
    shared: bool
    declarations: bool

    def encode(self) -> bytes:
        header = {
            "format": _FORMAT,
            "version": 2,
            "scope": "global" if self.shared else "project",
            "history": self.history,
            "declarations": self.declarations,
            "versions": sum(map(len, self.records.values())),
            "edges": len(self.edges),
        }
        lines = [header]
        lines.extend(
            dict(type="memory", **asdict(v))
            for versions in self.records.values()
            for v in versions
        )
        lines.extend(dict(type="edge", **asdict(edge)) for edge in self.edges)
        raw = "".join(
            json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
            for row in lines
        ).encode()
        if len(raw) > MAX_BYTES:
            raise ValueError("迁移文件超过 16 MiB")
        return raw


def capture(
    store: AtomicStore, *, shared: bool, history: bool, declarations: bool
) -> tuple[Snapshot, int]:
    """Called inside a single read transaction. Omit a whole chain if a version is sensitive."""
    scope = "" if shared else store.workspace
    where, params = store.view(history).predicate()
    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where} AND m.workspace=?
        AND (v.declared=0 OR ?) ORDER BY m.id,v.version""",
        (*params, scope, declarations),
    )
    records: dict[str, list[Version]] = {}
    excluded = set()
    denied = {
        r[0]
        for r in store.db.execute(
            "SELECT claim FROM profile_reviews WHERE workspace=? AND status='rejected'",
            (scope,),
        )
    }
    refs = {}
    for row in rows:
        item = store.memory(row)
        if item.id in excluded:
            continue
        sources = sorted(
            {
                source_ref(t)
                for (t,) in store.db.execute(
                    "SELECT turn_id FROM memory_sources WHERE version_id=?",
                    (item.rowid,),
                )
            }
        )
        v = Version.from_memory(item, sources)
        if v.private():
            excluded.add(item.id)
            records.pop(item.id, None)
            continue
        if (
            not v.declared
            and v.signal
            and (
                claim_digest(v.signal) in denied
                or claim_digest(inference_signal(item)) in denied
            )
        ):
            # Export the underlying observation without reviving a denied inference.
            v = replace(v, signal="")
        v.validate(declarations)
        records.setdefault(item.id, []).append(v)
        refs[item.rowid] = v
    edges = edges_for(store, {k: v.ref for k, v in refs.items() if v.id in records})
    return Snapshot(records, edges, history, shared, declarations), len(excluded)


def edges_for(store: AtomicStore, refs: dict[int, str]) -> list[Edge]:
    """Both endpoints must belong to the same prefiltered snapshot."""
    if not refs:
        return []
    edges = []
    for a, b, rel in store.db.execute(
        """SELECT src,dst,relation FROM memory_edges
        WHERE src IN (SELECT value FROM json_each(?))""",
        (json.dumps(list(refs)),),
    ):
        if b not in refs:
            continue
        if rel in ("same_entity", "related_event") and refs[a] > refs[b]:
            continue
        edges.append(Edge(refs[a], refs[b], rel))
    return sorted(edges, key=lambda e: (e.source, e.target, e.relation))


def _object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复字段")
    return obj


def decode(raw: bytes, *, shared: bool, declarations: bool) -> Snapshot:
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("迁移文件为空或超过 16 MiB")
    lines = iter(raw.removesuffix(b"\n").split(b"\n"))
    records: dict[str, list[Version]] = {}
    edges = []
    number = 1
    try:
        header = json.loads(next(lines).decode(), object_pairs_hook=_object)
        if (
            not isinstance(header, dict)
            or header.get("format") != _FORMAT
            or type(header.get("version")) is not int
            or header["version"] not in (1, 2)
            or type(header["history"]) is not bool
            or type(header["versions"]) is not int
            or type(header["edges"]) is not int
        ):
            raise ValueError("未知格式")
        for number, line in enumerate(lines, 2):
            row = json.loads(line.decode(), object_pairs_hook=_object)
            if not isinstance(row, dict):
                raise TypeError("记录格式错误")
            match row.pop("type"):
                case "memory":
                    ratings = {"importance", "confidence", "confirmed_at"}
                    if (header["version"] == 1 and ratings.intersection(row)) or (
                        header["version"] == 2 and not ratings.issubset(row)
                    ):
                        raise ValueError("评分字段与快照版本不匹配")
                    v = Version(**row)
                    v.validate(declarations)
                    records.setdefault(v.id, []).append(v)
                case "edge":
                    edge = Edge(**row)
                    if (
                        not isinstance(edge.source, str)
                        or not isinstance(edge.target, str)
                        or edge.relation not in RELATIONS
                    ):
                        raise ValueError("关系无效")
                    edges.append(edge)
                case _:
                    raise ValueError("未知记录")
    except (
        TypeError,
        KeyError,
        ValueError,
        OverflowError,
        RecursionError,
        OSError,
    ) as exc:
        raise ValueError(
            f"JSONL 第 {number} 行格式、版本、来源或敏感信息检查未通过"
        ) from exc
    if (
        header.get("scope") != ("global" if shared else "project")
        or header.get("declarations") is not declarations
    ):
        raise ValueError("文件范围或声明选项不匹配，请核对 --global 和 --declarations")
    refs = set()
    for versions in records.values():
        last = versions[-1]
        if last.closed_by is not None or (
            not header["history"] and (len(versions) > 1 or last.archived)
        ):
            raise ValueError("记忆末版本或历史选项无效")
        for old, new in itertools.pairwise(versions):
            if (
                new.version != old.version + 1
                or old.kind != new.kind
                or old.archived != new.archived
                or old.declared != new.declared
                or old.closed_by is None
                or (
                    old.closed_by == "superseded"
                    and (old.valid_until is None or old.valid_until > new.valid_from)
                )
            ):
                raise ValueError("版本不连续或有效期重叠")
        refs.update(v.ref for v in versions)
    if len(refs) != header["versions"] or len(edges) != header["edges"]:
        raise ValueError("文件记录数不符，可能被截断")
    if any(
        e.source not in refs or e.target not in refs or e.source == e.target
        for e in edges
    ):
        raise ValueError("关系端点缺失或自连接")
    return Snapshot(records, edges, header["history"], shared, declarations)
