"""Lexical seeding, bounded graph traversal and evidence ranking."""

import sqlite3
from dataclasses import dataclass
from time import monotonic, time

from .graph import pagerank
from .lexical import match_query, normalize
from .store import COLUMNS, TABLES, AtomicStore, Memory, View


@dataclass(frozen=True)
class Hit:
    memory: Memory
    path: tuple[str, ...]
    lexical_rank: int | None
    probability: float | None

    def reference(self) -> str:
        item = self.memory
        return f"[{item.id} v{item.version} {item.kind}] {item.content}"


@dataclass(frozen=True)
class Recall:
    hits: tuple[Hit, ...]
    fallback: str | None = None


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
    view = View(store.workspace, history, time() if at is None and not history else at)
    db = store.db
    with db:
        db.execute("BEGIN")
        direct = _lexical(db, query.strip(), view)
        ranks = {item.rowid: rank for rank, item in enumerate(direct, 1)}

        def lexical_only(reason: str | None = None) -> Recall:
            return Recall(
                tuple(Hit(m, (m.id,), ranks[m.rowid], None) for m in direct[:limit]),
                reason,
            )

        # Unbounded history can span incompatible time periods. Traverse only
        # a current or explicitly dated snapshot.
        if not direct or not graph or history:
            return lexical_only()
        deadline = monotonic() + graph_timeout
        seeds = direct[:5]
        try:
            records, paths, edges = _expand(db, view, seeds, deadline)
            if not edges:
                return lexical_only("no_edges")
            probabilities = pagerank(
                {m.rowid: 1 / ranks[m.rowid] for m in seeds}, edges
            )
            if monotonic() >= deadline:
                return lexical_only("graph_timeout")
            if probabilities is None:
                return lexical_only("not_converged")
        except TimeoutError:
            return lexical_only("graph_timeout")
        except sqlite3.OperationalError:
            return lexical_only("graph_unavailable")

        scores = {n: 1 / (20 + r) for n, r in ranks.items()}
        for r, n in enumerate(
            sorted(probabilities, key=probabilities.get, reverse=True), 1
        ):
            scores[n] = scores.get(n, 0) + 0.5 / (20 + r)
        for item in direct:
            records[item.rowid] = item
            paths[item.rowid] = (item.id,)
        best = direct[0].rowid
        ordered = sorted(scores, key=lambda n: (n != best, -scores[n], n))
        return Recall(
            tuple(
                Hit(records[n], paths[n], ranks.get(n), probabilities.get(n))
                for n in ordered[:limit]
            )
        )
