"""Point-in-time session views over active versions. Unscoped notes stay separate."""

import json
from collections import defaultdict
from dataclasses import dataclass, field

from .events import draft_open
from .inbox import pending_count
from .profiles import Profile, resolve_profiles
from .provenance import Evidence, approved_spans, unverified_automatic
from .routes import Connection, connections
from .session_index import SessionSummary
from .store import COLUMNS, TABLES, AtomicStore, Memory
from .temporal import time_label

_NAMES = {
    "person": "人物",
    "place": "地点",
    "project": "项目",
    "organization": "组织",
    "work": "作品",
}


@dataclass(frozen=True)
class Card:
    title: str
    memory: Memory
    evidence: tuple[Evidence, ...]
    entities: tuple[tuple[str, str], ...]
    event_id: str = ""
    revision: int = 1
    state: str = "unknown"
    details: dict[str, str] = field(default_factory=dict)
    draft: bool = False
    source_invalid: bool = False


@dataclass(frozen=True)
class SessionGraph:
    session_id: str
    cards: tuple[Card, ...]

    @property
    def links(self) -> tuple[Connection, ...]:
        return connections(
            ((self.session_id, c.memory, c.entities) for c in self.cards), cross=False
        )


@dataclass(frozen=True)
class SessionMemory:
    as_of: float
    unprocessed: int = 0
    sessions: tuple[SessionGraph, ...] = ()
    notes: tuple[Memory, ...] = ()
    profiles: tuple[Profile, ...] = ()
    user: str = ""
    summaries: tuple[SessionSummary, ...] = ()
    index: str | None = None
    memory: str = ""

    def supporting_cards(self, profile: Profile) -> tuple[Card, ...]:
        """Use exact versions from this snapshot, never another card with similar words."""
        if profile not in self.profiles:
            return ()
        by_version = {
            (c.memory.id, c.memory.version): c for s in self.sessions for c in s.cards
        }
        return tuple(
            c
            for m in profile.sources
            if (c := by_version.get((m.id, m.version)))
            and c.evidence
            and not c.source_invalid
        )

    def describe(self, view: str = "overview", *, show_ids: bool = True) -> str:
        if self.index is not None:
            if view == "notes":
                return (
                    f"USER.md\n{self.user or '尚未填写'}\n\n"
                    f"MEMORY.md\n{self.memory or '尚未填写'}"
                )
            if view == "episodes":
                return "\n\n".join(d.render() for d in self.summaries) or "暂无会话摘要"
            title = f"会话记忆 · 待整理 {self.unprocessed} 轮"
            return (
                title
                + "\n\n"
                + (self.index or "暂无会话索引")
                + "\n\n/summary 查看当前会话 · /summary 编号 查看指定摘要"
                + "\n/history 关键词 仅在本地查原话 · /consolidate 整理"
                + "\n/memory forget 编号 移除该摘要及所含轮次的原文索引"
            )
        labels = {s.session_id: i for i, s in enumerate(self.sessions, 1)}
        if view == "episodes":
            lines = [f"L0 · 会话情境 · 待整理 {self.unprocessed} 轮"]
            for session in reversed(self.sessions):
                name = (
                    session.session_id if show_ids else str(labels[session.session_id])
                )
                lines.append(
                    f"\n会话 {name} · {len(session.cards)} 条 · {len(session.links)} 组关联"
                )
                for card in session.cards:
                    m = card.memory
                    ref = f" [{m.id} v{m.version}]" if show_ids else ""
                    phase = " · 草稿" if card.draft else ""
                    if card.source_invalid:
                        phase = " · 来源已失效，不用于回答"
                    lines.append(f"  {card.title} · {m.kind}{ref}{phase}")
                    if card.state != "unknown" or card.details:
                        lines.append(
                            "  " + " · ".join([card.state, *card.details.values()])
                        )
                    if m.content != "\n".join(span.quote for span in card.evidence):
                        lines.append(f"  {m.content}")
                    for span in card.evidence:
                        marker = "假设" if span.role == "hypothesis" else "原话"
                        lines.append(f"  {marker}「{span.quote}」")
                        if span.entities:
                            lines.append(
                                "    "
                                + " · ".join(
                                    f"{_NAMES.get(kind, kind)} {name}"
                                    for kind, name in span.entities
                                )
                            )
                        for statement in span.statements():
                            if statement.relation:
                                lines.append(
                                    "    关系 · " + " → ".join(statement.relation)
                                )
            if self.notes:
                lines.append(f"\n独立记录 · {len(self.notes)} 条")
                for m in self.notes:
                    stamp = time_label(m.kind, m.occurred_at, None)
                    lines.append(f"{stamp} {m.content}".strip())
            return "\n".join(lines)
        if view == "connections":
            lines = []
            for link in self.connections:
                lines.append(
                    f"L1 · {link.kind} · {link.name} · 同名线索，需核对主体和时间"
                )
                for sid, m in zip(link.sessions, link.members, strict=True):
                    ref = f" [{m.id} v{m.version}]" if show_ids else ""
                    lines.append(f"  会话 {labels[sid]}{ref} · {m.content}")
            return "\n".join(lines) or "暂无跨会话线索"
        if view != "overview":
            raise ValueError("请选择 episodes、connections 或 overview")
        lines = [
            f"L0 · {len(self.sessions)} 个会话 · 待整理 {self.unprocessed} 轮",
            f"L1 · {len(self.connections)} 组跨会话线索",
            "L2 · 长期画像",
        ]
        if self.user:
            lines.append("## USER.md\n" + self.user)
        lines.extend(
            p.reference(show_ids=show_ids)
            + (
                " · 两个独立会话提供依据"
                if p.status == "supported" and len(self.supporting_cards(p)) == 2
                else ""
            )
            for p in self.profiles
            if p.active
        )
        return "\n".join(lines)

    @property
    def connections(self) -> tuple[Connection, ...]:
        return connections(
            (
                (s.session_id, c.memory, c.entities)
                for s in self.sessions
                for c in s.cards
            ),
            cross=True,
        )


def inspect_sessions(store: AtomicStore, instant: float, user: str) -> SessionMemory:
    where, params = store.view().predicate()
    if not store.supports_cards:
        rows = store.db.execute(
            f"SELECT {COLUMNS} FROM {TABLES} WHERE {where} ORDER BY v.id", params
        )
        return SessionMemory(
            instant,
            notes=tuple(store.memory(row) for row in rows),
            profiles=tuple(resolve_profiles(store, user)),
            user=user,
        )
    rows = store.db.execute(
        f"""SELECT {COLUMNS},c.session_id,c.title FROM {TABLES}
        LEFT JOIN memory_cards c ON c.version_id=v.id
        WHERE {where} ORDER BY v.id""",
        params,
    )
    groups = defaultdict(list)
    notes = []
    known = []
    for row in rows:
        item = store.memory(row[:-2])
        if row[-2] is None:
            notes.append(item)
        else:
            known.append((item, row[-2], row[-1]))
    evidence = defaultdict(list)
    cards = [m for m, _, _ in known]
    invalid = unverified_automatic(store, cards)
    for span in approved_spans(store, cards):
        evidence[span.memory_id].append(span)
    meta = {}
    if any(
        r[1] == "event_id" for r in store.db.execute("PRAGMA table_info(memory_cards)")
    ):
        meta = {
            r[0]: r[1:]
            for r in store.db.execute(
                f"""SELECT v.id,c.event_id,c.revision,c.state,c.details
        FROM {TABLES} JOIN memory_cards c ON v.id=c.version_id WHERE {where}""",
                params,
            )
        }
    for item, sid, title in known:
        eid, revision, state, details = meta.get(item.rowid, (None, 1, "unknown", "{}"))
        last = max((s.stated_at for s in evidence[item.id]), default=item.recorded_at)
        stale = item.rowid in invalid
        groups[sid].append(
            Card(
                title,
                item,
                tuple(evidence[item.id]),
                ()
                if stale
                else tuple(
                    sorted({tag for s in evidence[item.id] for tag in s.entities})
                ),
                eid or item.id,
                revision,
                state,
                json.loads(details),
                not stale and draft_open(item.kind, state, last, instant),
                source_invalid=stale,
            )
        )
    return SessionMemory(
        instant,
        pending_count(store.db, store.workspace),
        tuple(SessionGraph(sid, tuple(cards)) for sid, cards in groups.items()),
        tuple(notes),
        tuple(resolve_profiles(store, user)),
        user,
    )
