"""Bounded lexical retrieval over the enabled snapshots in one workspace."""

import re
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize, query_terms, terms

from .store import SkillInfo, SkillRegistry

LOCAL_LIMIT = 20
VISIBLE_LIMIT = 3
_STOP = frozenset(
    [
        "the",
        "and",
        "for",
        "from",
        "to",
        "of",
        "in",
        "on",
        "is",
        "it",
        "can",
        "you",
        "please",
        "how",
        "do",
        "this",
        "my",
        "with",
        "me",
        "a",
        "an",
        "帮忙",
        "帮助",
        "一下",
        "项目",
        "文件",
        "内容",
        "当前",
        "进行",
    ]
)


@dataclass(frozen=True)
class SkillMatch:
    item: SkillInfo
    score: float
    reason: str
    strong: bool
    topic: str = ""


def _literal(query: str, label: str) -> bool:
    label = normalize(label)
    if len(label) < 2 or label in _STOP:
        return False
    if label.isascii():
        return bool(
            re.search(r"(?<![a-z0-9_-])" + re.escape(label) + r"(?![a-z0-9_-])", query)
        )
    return label in query


def _score(
    item: SkillInfo, query: str, words: set[str], conditions: str, body: str
) -> SkillMatch | None:
    aliases = (*item.aliases, *item.local_aliases)
    reason = "lexical"
    if _literal(query, item.name):
        reason = "name"
    elif any(_literal(query, label) for label in aliases):
        reason = "alias"

    metadata = terms(" ".join((item.name, *aliases, item.description)))
    primary = words.intersection(metadata) | words.intersection(conditions.split())
    hits = primary | words.intersection(body.split())
    coverage = len(primary) / len(words)
    # A named topic repeated in the description can surface a summary even
    # in a long request. It never authorizes loading the body like an alias.
    if reason == "lexical" and primary and item.categories:
        description = normalize(item.description)
        for topic in item.categories:
            if _literal(query, topic) and _literal(description, topic):
                return SkillMatch(item, 70 + 10 * coverage, reason, False, topic)
    # A solitary token or a category alone is too weak.
    if reason == "lexical" and (
        (len(primary) < 2 and len(hits) < 3) or len(hits) / len(words) < 0.25
    ):
        return None
    category = words.intersection(terms(" ".join(item.categories)))
    score = 50 * coverage + 20 * len(hits) / len(words) + min(10, 5 * len(category))
    if reason != "lexical":
        score += 100
    strong = reason != "lexical" or (len(primary) >= 3 and coverage >= 0.75)
    return SkillMatch(item, score, reason, strong)


def unique_label(registry: SkillRegistry, query: str) -> SkillMatch | None:
    """A unique literal beats every description-only match by at least 20."""
    # Only use the shortcut when literal labels are covered by the tokens.
    # Mixed scripts can match a substring across a token boundary.
    if not re.fullmatch(r"[a-z0-9]+(?:[ -][a-z0-9]+)*|[\u3400-\u9fff]+", query):
        return None
    tokens = set(terms(query))
    words = set(query_terms(query)) - _STOP
    if not words or len(tokens) > 64:
        return None
    expression = " OR ".join(f'"{word}"' for word in sorted(tokens))
    rows = registry.db.execute(
        f"""SELECT s.id FROM skill_fts JOIN skills s ON s.id=skill_fts.rowid
           WHERE skill_fts MATCH ? AND s.workspace IN ('',?)
             AND s.enabled=1 AND s.status='ready' AND NOT {registry.hold_expression} LIMIT ?""",
        (
            "{name aliases} : (" + expression + ")",
            registry.workspace,
            VISIBLE_LIMIT + 1,
        ),
    ).fetchall()
    # Shared tokens can belong to different names. Prove uniqueness only
    # when the entire shortlist fits, otherwise use the ordinary ranking.
    if len(rows) > VISIBLE_LIMIT:
        return None
    found = None
    for (skill_id,) in rows:
        item = registry.get(skill_id)
        hit = _score(item, query, words, "", "")
        if not hit or hit.reason == "lexical":
            continue
        labels = " ".join((item.name, *item.aliases, *item.local_aliases))
        if found or words.isdisjoint(terms(labels)):
            return None
        found = hit
    return found


def search_skills(
    registry: SkillRegistry, query: str, *, category: str | None = None
) -> list[SkillMatch]:
    """Filter before LIMIT. BM25 breaks ties after lexical coverage and category boosts."""
    query = normalize(query)
    words = set(query_terms(query)) - _STOP
    if not words:
        return []
    # Only lexical tokens can reach MATCH. User text never becomes an FTS expression.
    expression = " OR ".join(f'"{word}"' for word in sorted(words))
    prefix = normalize(category or "").strip("/")
    rows = registry.db.execute(
        f"""SELECT s.id, skill_fts.conditions, skill_fts.body
           FROM skill_fts JOIN skills s ON s.id=skill_fts.rowid
           JOIN skill_versions v ON v.skill_id=s.id AND v.version=s.version
           WHERE skill_fts MATCH :expression AND s.workspace IN ('',:workspace) AND s.enabled=1
             AND s.status='ready' AND NOT {registry.hold_expression}
             AND (:prefix='' OR EXISTS (
                SELECT 1 FROM json_each(v.categories)
                WHERE instr(lower(trim(value,'/')) || '/', :prefix || '/')=1))
           ORDER BY s.name=:query DESC,
             (instr(:query,s.name)>0
               OR EXISTS (SELECT 1 FROM json_each(v.aliases) WHERE instr(:query,lower(value))>0)
               OR EXISTS (SELECT 1 FROM json_each(s.local_aliases) WHERE instr(:query,lower(value))>0)
             ) DESC,
             EXISTS (SELECT 1 FROM json_each(v.categories)
                     WHERE length(value)>1 AND instr(:query,lower(value))>0
                       AND instr(lower(v.description),lower(value))>0) DESC,
             bm25(skill_fts,12,10,5,5,2,1), s.name, s.workspace
           LIMIT :max_hits""",
        {
            "expression": expression,
            "workspace": registry.workspace,
            "prefix": prefix,
            "query": query,
            "max_hits": LOCAL_LIMIT,
        },
    )
    matches = []
    for skill_id, conditions, body in rows:
        item = registry.get(skill_id)
        if match := _score(item, query, words, conditions, body):
            matches.append(match)
    return sorted(matches, key=lambda hit: -hit.score)


def category_paths(registry: SkillRegistry, prefix: str = "") -> list[str]:
    """Complete paths among enabled global and current-project categories."""
    prefix = normalize(prefix)
    return sorted(
        {
            path
            for item in registry.list()
            for path in item.categories
            if normalize(path).startswith(prefix)
        }
    )
