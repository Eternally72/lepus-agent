"""Typed co-mentions are navigation paths, never identity or factual inference."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import write_transaction

from .mentions import query_anchor
from .provenance import Evidence, approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Memory
from .temporal import time_label


@dataclass(frozen=True)
class Connection:
    kind: str
    name: str
    sessions: tuple[str, ...]
    members: tuple[Memory, ...]
    evidence: tuple[Evidence, ...] = field(default=(), repr=False)

    @property
    def level(self) -> str:
        return "L1" if len(set(self.sessions)) > 1 else "L0"

    @property
    def excerpts(self) -> tuple[str, ...]:
        if self.evidence:
            return tuple(e.quote for e in self.evidence)
        return tuple(m.content for m in self.members)

    @property
    def revision(self) -> str:
        versions = " ".join(f"{m.id}/{m.version}" for m in self.members)
        if self.evidence:
            versions += json.dumps(self.excerpts, ensure_ascii=False)
        return hashlib.sha256(
            f"{self.kind} {self.name} {versions}".encode()
        ).hexdigest()[:16]

    def render(
        self, items: tuple[Memory, ...], statements: dict, *, qualified=None
    ) -> str:
        lines = [
            f"L1 · 跨会话同名线索 · {self.kind} {self.name}。分别核对主体和时间，不跨会话补指代或推断同一身份。"
        ]
        if self.kind == "chain":
            scope = "跨会话" if self.level == "L1" else "同会话"
            lines = [
                f"{self.level} · {scope}证据链 · {self.name}。逐步核对关系、主体和时间，不能仅凭同名推断身份。"
            ]
        labels = {}
        for i, (sid, m, text) in enumerate(
            zip(self.sessions, self.members, self.excerpts, strict=True)
        ):
            if m in items:
                n = labels.setdefault(sid, len(labels) + 1)
                if qualified and m.id in qualified:
                    lines.extend(
                        f"会话 {n} · {m.kind} {time_label(m.kind, m.occurred_at, s.stated_at)} "
                        f"[{m.id} v{m.version}] 已批准原话「{s.quote}」"
                        for s in qualified[m.id]
                    )
                    continue
                when = (
                    self.evidence[i].stated_at
                    if self.evidence
                    else statements.get((m.id, m.version))
                )
                dates = time_label(m.kind, m.occurred_at, when)
                lines.append(
                    f"会话 {n} · {m.kind} {dates} [{m.id} v{m.version}] {text}"
                )
        return "\n".join(lines)


def connections(entries, *, cross: bool) -> tuple[Connection, ...]:
    # Group incidence lists, never materialize O(n^2) pairs. Preserve per-session order.
    groups = defaultdict(list)
    for sid, item, entities in entries:
        for key in entities:
            groups[key].append((sid, item))
    return tuple(
        Connection(tag, name, tuple(s for s, _ in rows), tuple(m for _, m in rows))
        for (tag, name), rows in groups.items()
        if len(rows) > 1 and (not cross or len({s for s, _ in rows}) > 1)
    )


def routes(store: AtomicStore, query: str, *, limit: int = 3) -> tuple[Connection, ...]:
    """A bounded, exact name lookup. Fail closed on ambiguous or overly broad matches."""
    text = normalize(query)
    if not 2 <= len(text) <= 4000 or limit < 2:
        return ()
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT DISTINCT e.name,e.kind FROM memory_entities e
               JOIN memory_versions v ON v.id=e.version_id JOIN memories m ON m.id=v.memory_id
               WHERE {where} AND m.workspace=? AND instr(?,e.name)>0 LIMIT 17""",
        (*params, store.workspace, text),
    ).fetchall()
    if len(rows) > 16:
        return ()
    anchor = query_anchor(text, ((kind, name) for name, kind in rows))
    if not anchor:
        return ()
    kind, name = anchor
    rows = store.db.execute(
        f"""SELECT {COLUMNS},c.session_id FROM {TABLES}
             JOIN memory_cards c ON c.version_id=v.id JOIN memory_entities e ON e.version_id=v.id
             WHERE {where} AND m.workspace=? AND e.kind=? AND e.name=?
             ORDER BY v.id DESC LIMIT 64""",
        (*params, store.workspace, kind, name),
    )
    # Give different sessions a place before secondary matches in the same session.
    counts = defaultdict(int)
    entries = []
    candidates = [(row[-1], store.memory(row[:-1])) for row in rows]
    verified = {
        (s.session_id, s.memory_id)
        for s in approved_spans(store, (m for _, m in candidates))
        if anchor in s.entities
    }
    for sid, item in candidates:
        if (sid, item.id) not in verified:
            continue
        counts[sid] += 1
        entries.append((counts[sid], sid, item))
    entries.sort(key=lambda e: e[0])
    return connections(
        ((sid, item, [(kind, name)]) for _, sid, item in entries[:limit]), cross=True
    )


def disconnect(
    store: AtomicStore, memory_id: str, version: int, kind: str, name: str
) -> None:
    """Remove one entity from one reviewed version without erasing its evidence."""
    with write_transaction(store.db):
        item = store.get(memory_id)
        if (
            item.workspace != store.workspace
            or item.version != version
            or not store.db.execute(
                "DELETE FROM memory_entities WHERE version_id=? AND kind=? AND name=?",
                (item.rowid, kind, normalize(name)),
            ).rowcount
        ):
            raise ValueError("关联不存在或已变更")
