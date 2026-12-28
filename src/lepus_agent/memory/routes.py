"""Typed co-mentions are navigation paths, never identity or factual inference."""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from lepus_agent.shared.lexical import normalize, query_terms
from lepus_agent.storage.transaction import write_transaction

from .lexical import topic_words
from .provenance import Evidence, approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Memory
from .taxonomy import matches_type, mentions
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

    def render(self, items: tuple[Memory, ...], statements: dict) -> str:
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


def query_anchor(query: str, tags) -> tuple[str, str] | None:
    named = {
        (kind, name)
        for kind, name in tags
        if mentions(query, name) and matches_type(query, kind, name)
    }
    return named.pop() if len(named) == 1 else None


def topic_terms(query: str, name: str) -> set[str]:
    # Removing the name *before* tokenization also removes CJK bigrams
    # straddling its boundary. "林舟的" alone is not a shared subject.
    text = query.replace(f"{name}项目", " ").replace(f"project {name}", " ")
    return topic_words(set(query_terms(text.replace(name, " ")))) - {
        "get",
        "got",
        "her",
        "him",
        "them",
    }


def name_only(store: AtomicStore, query: str, items: list[Memory]) -> set[str]:
    """Discard a name-only match only when stronger evidence is already available."""
    if len(items) < 2 or not store.supports_cards:
        return set()
    spans = approved_spans(store, items)
    anchor = query_anchor(query, (tag for s in spans for tag in s.entities))
    if not anchor or not (words := topic_terms(query, anchor[1])):
        return set()
    named = set()
    specific = set()
    for s in spans:
        if anchor in s.entities:
            named.add(s.memory_id)
            if words.intersection(topic_terms(normalize(s.quote), anchor[1])):
                specific.add(s.memory_id)
    return named - specific if specific else set()


def mismatched_types(
    store: AtomicStore, text: str, candidates: list[Memory]
) -> set[int]:
    """Check only the already visible candidate versions, never the entire entity index."""
    if (
        not candidates
        or not re.search(r"《|项目|公司|\bproject\s", text)
        or not store.supports_cards
    ):
        return set()
    rows = store.db.execute(
        """SELECT version_id,kind,name FROM memory_entities
           WHERE version_id IN (SELECT value FROM json_each(?)) AND instr(?,name)>0""",
        (json.dumps([m.rowid for m in candidates]), text),
    )
    return {
        key
        for key, kind, name in rows
        if mentions(text, name) and not matches_type(text, kind, name)
    }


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
    for row in rows:
        sid = row[-1]
        counts[sid] += 1
        entries.append((counts[sid], sid, store.memory(row[:-1])))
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
