"""Lexical seeding, bounded graph traversal and evidence ranking."""

import sqlite3
from dataclasses import dataclass
from time import monotonic, time

from lepus_agent.shared.lexical import match_query, normalize, query_terms
from lepus_agent.storage.transaction import new_transaction

from .graph import pagerank
from .lexical import weak_overlap
from .lifecycle import Signals, assess
from .store import COLUMNS, TABLES, AtomicStore, Memory, View


@dataclass(frozen=True)
class Hit:
    memory: Memory
    path: tuple[str, ...]
    lexical_rank: int | None
    probability: float | None
    base_score: float
    signals: Signals | None

    @property
    def score(self) -> float:
        return self.base_score * (self.signals.multiplier if self.signals else 1.0)

    def reference(self) -> str:
        item = self.memory
        warning = self.signals.warning if self.signals else ""
        return f"[{item.id} v{item.version} {item.kind}{warning}] {item.content}"


@dataclass(frozen=True)
class Recall:
    hits: tuple[Hit, ...]
    fallback: str | None = None
    at: float | None = None


def _lexical(db: sqlite3.Connection, query: str, view: View) -> list[Memory]:
    where, params = view.predicate()
    match = match_query(query)
    # Exact aliases also cover identifiers with punctuation, e.g. CI-17.
    rows = db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES}
        JOIN memory_aliases a ON a.version_id=v.id
        WHERE {where} AND a.alias=? ORDER BY v.id DESC LIMIT 20""",
        (*params, normalize(query)),
    ).fetchall()
    if match:
        rows.extend(
            db.execute(
                f"""SELECT {COLUMNS} FROM {TABLES}
            JOIN memory_fts ON memory_fts.rowid=v.id
            WHERE {where} AND memory_fts MATCH ?
            ORDER BY bm25(memory_fts,1.0,2.0),v.id DESC LIMIT 20""",
                (*params, match),
            )
        )
    elif len(query) <= 2:
        rows.extend(
            db.execute(
                f"""SELECT {COLUMNS} FROM {TABLES}
            WHERE {where} AND instr(lower(v.content),?)>0 ORDER BY v.id DESC LIMIT 20""",
                (*params, normalize(query)),
            )
        )
    return list({row[0]: Memory(*row) for row in rows}.values())[:20]


def _expand(db: sqlite3.Connection, view: View, seeds: list[Memory], deadline: float):
    where, params = view.predicate()
    records = {item.rowid: item for item in seeds}
    paths = {item.rowid: (item.id,) for item in seeds}
    edges: dict[int, dict[int, float]] = {}
    frontier = list(records)
    for _ in range(2):
        pending = []
        for src in frontier:
            if monotonic() >= deadline:
                raise TimeoutError
            rows = db.execute(
                f"""SELECT {COLUMNS}, e.relation, e.weight FROM {TABLES}
                JOIN memory_edges e ON e.dst=v.id
                WHERE {where} AND e.src=? ORDER BY e.weight DESC, v.id DESC, e.relation LIMIT 5""",
                (*params, src),
            )
            for row in rows:
                item = Memory(*row[:-2])
                relation, weight = row[-2:]
                dst = item.rowid
                edges.setdefault(src, {}).setdefault(dst, weight)
                if dst not in records:
                    records[dst] = item
                    paths[dst] = (*paths[src], relation, item.id)
                    pending.append(dst)
        frontier = pending
    return records, paths, edges


def recall(
    store: AtomicStore,
    query: str,
    *,
    history: bool = False,
    at: float | None = None,
    graph: bool = True,
    lifecycle: bool = True,
    automatic: bool = False,
    limit: int = 8,
    graph_timeout: float = 0.1,
) -> Recall:
    """One consistent read, including visibility filtering before both Top-K steps."""
    if not isinstance(query, str) or not 0 < len(query.strip()) <= 4000:
        raise ValueError("检索词须为 1～4000 个字符")
    if type(history) is not bool or (history and at is not None):
        raise ValueError("history 和 at 不能同时指定")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("limit 必须为 1～20")
    now = time()
    view = View(store.workspace, history, now if at is None and not history else at)
    db = store.db
    with new_transaction(db, write=False):
        direct = _lexical(db, query.strip(), view)
        if automatic and not history and at is None:
            words = set(query_terms(query))
            direct = [
                m for m in direct if not weak_overlap(words, m.content, m.aliases)
            ]
        ranks = {item.rowid: rank for rank, item in enumerate(direct, 1)}
        records = {item.rowid: item for item in direct}
        paths = {item.rowid: (item.id,) for item in direct}
        probabilities = {}
        fallback = None

        # Unbounded history can span incompatible time periods. Traverse only
        # a current or explicitly dated snapshot.
        if direct and graph and not history:
            deadline = monotonic() + graph_timeout
            seeds = direct[:5]
            try:
                neighbors, routes, edges = _expand(db, view, seeds, deadline)
                if not edges:
                    fallback = "no_edges"
                else:
                    result = pagerank(
                        {m.rowid: 1 / ranks[m.rowid] for m in seeds}, edges
                    )
                    if monotonic() >= deadline:
                        fallback = "graph_timeout"
                    elif result is None:
                        fallback = "not_converged"
                    else:
                        probabilities = result
                        records = neighbors | records
                        paths = routes | paths
            except TimeoutError:
                fallback = "graph_timeout"
            except sqlite3.OperationalError:
                fallback = "graph_unavailable"

        scores = {n: 1 / (20 + r) for n, r in ranks.items()}
        for r, n in enumerate(
            sorted(probabilities, key=probabilities.get, reverse=True), 1
        ):
            scores[n] = scores.get(n, 0) + 0.5 / (20 + r)
        # A historical request should never be reranked by a later assessment.
        adjust = lifecycle and not history and at is None
        hits = [
            Hit(
                item,
                paths[n],
                ranks.get(n),
                probabilities.get(n),
                scores[n],
                assess(item, now) if adjust else None,
            )
            for n, item in records.items()
        ]
        if not hits:
            return Recall((), fallback, at)

        # Keep the strongest direct evidence ahead of graph-only candidates.
        # An exact alias always wins over a fuzzy match.
        exact = normalize(query)

        def priority(hit: Hit) -> tuple[bool, float]:
            weight = hit.signals.multiplier if hit.signals else 1.0
            return exact in hit.memory.aliases, weight / (20 + ranks[hit.memory.rowid])

        best = max((h for h in hits if h.lexical_rank), key=priority)
        hits.sort(key=lambda hit: (hit is not best, -hit.score, hit.memory.rowid))
        return Recall(tuple(hits[:limit]), fallback, at)
