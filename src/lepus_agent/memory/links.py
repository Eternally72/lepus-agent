"""Separately review relationships between two approved spans of one user turn."""

import json
import sqlite3
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from uuid import uuid4

from lepus_agent.learning.review import review_one
from lepus_agent.tracing import Observer, trace_for

from .policy import MemoryPolicy
from .provenance import approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Clock, Memory, system_time

_LABELS = {"caused_by": "原因", "depends_on": "前置条件", "supports": "依据"}


@dataclass(frozen=True)
class LinkProposal:
    id: str
    turn_id: str
    source: Memory
    relation: str
    target: Memory
    source_quote: str
    target_quote: str

    def details(self, *, show_ids: bool = True) -> str:
        lines = ["建议关联两条已批准的记忆"]
        for label, item, quote in (
            ("事项", self.source, self.source_quote),
            (_LABELS[self.relation], self.target, self.target_quote),
        ):
            ref = f" {item.id} v{item.version}" if show_ids else ""
            lines.append(f"{label}{ref} · {item.content}")
            if item.content != quote:
                lines.append(f"本轮原话「{quote}」")
        return "\n".join([*lines, "拒绝关联仍保留两条记忆。"])

    def describe(self) -> str:
        return f"{self.id} · {self.relation}\n{self.details()}"


def propose_links(db: sqlite3.Connection, links: object, ids: list[str | None]) -> int:
    """Only map model-local positions, never identifiers supplied by the model."""
    if not isinstance(links, list) or len(links) > len(ids):
        return 0
    graph = TopologicalSorter()
    proposed = set()
    for item in links:
        if not isinstance(item, dict) or item.keys() != {"from", "type", "to"}:
            continue
        a, b, rel = item.get("from"), item.get("to"), item.get("type")
        # The graph uses supports for a traversal from the claim to its evidence.
        if rel == "supported_by":
            rel = "supports"
        if (
            type(a) is not int
            or type(b) is not int
            or a == b
            or not (1 <= a <= len(ids) and 1 <= b <= len(ids))
            or not isinstance(rel, str)
            or rel not in _LABELS
        ):
            continue
        src, dst = ids[a - 1], ids[b - 1]
        if src and dst:
            graph.add(src, dst)
            proposed.add((src, dst, rel))
    try:
        graph.prepare()
    except CycleError:
        # A contradictory plan should not cost the user the individual facts.
        return 0
    db.executemany(
        "INSERT INTO memory_link_proposals(id,src,dst,relation) VALUES(?,?,?,?)",
        (("link-" + uuid4().hex, *edge) for edge in sorted(proposed)),
    )
    return len(proposed)


def pending_links(
    db: sqlite3.Connection,
    workspace: Path,
    policy: MemoryPolicy,
    proposal_id: str | None = None,
    *,
    now: Clock = system_time,
) -> list[LinkProposal]:
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    store = AtomicStore(db, workspace, "link-review", now=now)
    where, params = store.view().predicate()
    # The source operation is immutable. Never rebind an endpoint to a revision.
    pairs = db.execute(
        f"""WITH live AS NOT MATERIALIZED (
            SELECT c.id AS candidate,c.turn_id,v.id AS vid
            FROM memory_candidates c
            JOIN memory_sources s ON s.turn_id=c.turn_id AND s.operation_id='review-'||c.id
            JOIN memory_versions v ON s.version_id=v.id
            JOIN memories m ON m.id=v.memory_id
            WHERE {where} AND m.workspace=? AND v.version=m.version AND c.status='approved'
        )
        SELECT p.id,p.relation,a.turn_id,a.vid,b.vid
        FROM memory_link_proposals p
        JOIN live a ON a.candidate=p.src
        JOIN live b ON b.candidate=p.dst AND a.turn_id=b.turn_id
        WHERE a.vid!=b.vid AND (? IS NULL OR p.id=?)
        AND NOT EXISTS(SELECT 1 FROM memory_edges e WHERE e.src=a.vid AND e.dst=b.vid AND e.relation=p.relation)
        ORDER BY p.rowid LIMIT 100""",
        (*params, store.workspace, proposal_id, proposal_id),
    ).fetchall()
    if not pairs:
        return []
    # Fetch the bounded set of versions together rather than loading both
    # endpoints for every proposal separately.
    ids = {i for _, _, _, a, b in pairs for i in (a, b)}
    memories = {
        row[0]: store.memory(row)
        for row in db.execute(
            f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where}
                AND v.id IN (SELECT value FROM json_each(?)) AND v.version=m.version""",
            (*params, json.dumps(sorted(ids))),
        )
    }
    quotes = {
        (s.memory_id, s.version, s.turn_id): s.quote
        for s in approved_spans(store, memories.values())
    }
    result = []
    for key, relation, turn, src, dst in pairs:
        a, b = memories.get(src), memories.get(dst)
        if not a or not b or relation not in _LABELS:
            continue
        left = quotes.get((a.id, a.version, turn))
        right = quotes.get((b.id, b.version, turn))
        if left and right:
            result.append(LinkProposal(key, turn, a, relation, b, left, right))
    return result


def decide_link(
    db: sqlite3.Connection,
    workspace: Path,
    policy: MemoryPolicy,
    proposal_id: str,
    *,
    approve: bool,
    now: Clock = system_time,
    on_trace: Observer | None = None,
) -> None:
    if type(approve) is not bool or policy.write == "off":
        raise ValueError("请开启写入并明确批准或拒绝关系")

    def live():
        for item in pending_links(db, workspace, policy, proposal_id, now=now):
            yield item.id, item

    trace = trace_for(on_trace if not db.in_transaction else None)
    with (
        trace.span("memory.link_review", approve=approve) as info,
        review_one(
            db, proposal_id, live, stale="关系不存在、已处理或来源已变化"
        ) as item,
    ):
        if approve:
            store = AtomicStore(db, workspace, "link-review", now=now)
            store.link(item.source, item.target, item.relation)
        db.execute("DELETE FROM memory_link_proposals WHERE id=?", (item.id,))
        info.update(
            outcome="approved" if approve else "rejected",
            relation=item.relation,
            source=(item.source.id, item.source.version),
            target=(item.target.id, item.target.version),
        )
