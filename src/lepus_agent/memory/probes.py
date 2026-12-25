"""Complete a missing field with a small, ephemeral path over named L0 mentions."""

import json
import re
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize

from .routes import Connection
from .selection import disputed_versions
from .store import COLUMNS, TABLES, Memory
from .taxonomy import matches_type, mentions

_QUESTIONS = {
    "place": r"在哪|哪里|哪儿|哪座城市|什么地方|\bwhere\b",
    "person": r"谁|哪位|\bwho\b",
    "time": r"何时|什么时候|哪天|哪一年|几号|\bwhen\b",
    "result": r"结果如何|结果是什么|成功了吗|\boutcome\b",
}
_UNSAFE = re.compile(
    r"那边|那里|可能|假如|如果|大概|不确定|未确认|曾经|以前|\b(?:there|maybe|if|previously)\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


@dataclass(frozen=True)
class Node:
    item: Memory
    sid: str
    tags: tuple[tuple[str, str], ...]
    details: dict

    def supplies(self, field, query):
        if field == "time":
            return self.item.occurred_at is not None or "start" in self.details
        if field == "result":
            return "result" in self.details
        return any(k == field and name not in query for k, name in self.tags)


def _nodes(store, *, ids=(), pivot=None):
    where, params = store.view().predicate()
    if pivot:
        cond = "v.id IN (SELECT version_id FROM memory_entities WHERE name=?)"
        arg = pivot[1]
    else:
        cond = "v.id IN (SELECT value FROM json_each(?))"
        arg = json.dumps(ids)
    rows = store.db.execute(
        f"""SELECT {COLUMNS},c.session_id,c.details,
        (SELECT json_group_array(json_array(kind,name)) FROM memory_entities WHERE version_id=v.id)
        FROM {TABLES} JOIN memory_cards c ON c.version_id=v.id
        WHERE {where} AND m.workspace=? AND v.declared=0 AND v.signal='' AND {cond}
        ORDER BY v.id DESC LIMIT 17""",
        (*params, store.workspace, arg),
    ).fetchall()
    if len(rows) > 16:
        return []
    nodes = []
    for row in rows:
        item = store.memory(row[:-3])
        names = tuple(
            (k, n) for k, n in json.loads(row[-1]) if n in normalize(item.content)
        )
        if pivot and pivot not in names:
            return []  # Collision or revoked typed membership
        if names and not _UNSAFE.search(item.content):
            nodes.append(Node(item, row[-3], names, json.loads(row[-2])))
    conflicts = disputed_versions(store, (n.item for n in nodes))
    return [n for n in nodes if (n.item.id, n.item.version) not in conflicts]


def probe(store, query, hits, config):
    depth = min(
        2, config.graph_hops, config.graph_max_sources - 1, config.max_sources - 1
    )
    fields = [k for k, r in _QUESTIONS.items() if re.search(r, query)]
    if depth < 1 or len(fields) != 1 or not hits:
        return ()
    field = fields[0]
    roots = _nodes(store, ids=[h.memory.rowid for h in hits[: config.graph_seeds]])
    named = {
        tag
        for n in roots
        for tag in n.tags
        if mentions(query, tag[1]) and matches_type(query, *tag)
    }
    if len(named) != 1:
        return ()
    anchor = named.pop()
    roots = [n for n in roots if anchor in n.tags]
    if not roots or any(n.supplies(field, query) for n in roots):
        return ()
    paths = [(n,) for n in roots]
    seen = {anchor}
    for _ in range(depth):
        options = {}
        for path in paths:
            for key in path[-1].tags:
                if key not in seen and key[0] in (
                    "project",
                    "work",
                    "organization",
                    "person",
                ):
                    options.setdefault(key, []).append(path)
        if not options or len(options) > 2:
            break
        seen.update(options)
        paths = []
        answers = []
        for pivot, parents in options.items():
            for n in _nodes(store, pivot=pivot):
                for parent in parents:
                    if any(p.item.id == n.item.id for p in parent):
                        continue
                    path = (*parent, n)
                    years = set(_YEAR.findall(query))
                    for p in path:
                        years.update(_YEAR.findall(p.item.content))
                    if len(years) > 1:
                        continue
                    if n.supplies(field, query):
                        if len({p.sid for p in path}) > 1:
                            answers.append(
                                Connection(
                                    "chain",
                                    anchor[1],
                                    tuple(p.sid for p in path),
                                    tuple(p.item for p in path),
                                )
                            )
                    elif len(paths) < 8:
                        paths.append(path)
        if answers:
            return tuple(dict.fromkeys(answers))[:4]
    return ()
