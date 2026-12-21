"""Search a bounded dialogue frontier before allocating context slots."""

import re
from collections import Counter
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING

from .policy import RetrievalConfig

if TYPE_CHECKING:
    from .dialogue import DialogueRanker


_CURRENT = re.compile(
    r"\b(?:now|currently|current|recent\w*|latest|last|today)\b|现在|当前|最近|最新|上次"
)
_INVENTORY = re.compile(
    r"\b(?:all|both|each|ever|list|how many|total|combined|in common|different|used to)\b"
    r"|\b(?:what|which) (?:are|were|(?!does\b)[a-z]{3,}s)\b|分别|哪些|以前|曾经|一共|总计|总共|多少|都去过|列出"
)


_PERSON = re.compile(r"\b(?:i|my)\b|我", re.IGNORECASE)


@dataclass(frozen=True)
class SearchPlan:
    targets: frozenset[str]
    many: bool
    historical: bool
    topic: str | None
    follow: tuple[str, ...]


def inventory(text: str) -> bool:
    return bool(_INVENTORY.search(text) and not _CURRENT.search(text))


def followup_terms(question: str) -> tuple[str, ...]:
    """Expand a reported action only when a seed confirms the predicate."""
    if re.search(r"\b(?:recommend\w*|suggest\w*|advice)\b|推荐|建议", question):
        return ("recommend", "suggest", "推荐", "建议")
    return ()


def explore(
    index: DialogueRanker,
    config: RetrievalConfig,
    values: dict[int, float],
    plan: SearchPlan,
    weights,
    stages,
):
    """Bound search separately from injection. Each predecessor is visited once."""
    paths = {i: (i,) for i in values}
    direct = values.copy()
    frontier = dict(values)
    visited = set()
    strength = min(1.0, config.graph_weight)
    for _ in range(config.graph_seeds):
        if not frontier:
            break
        i = max(frontier, key=lambda n: (frontier[n], -n))
        source = frontier.pop(i)
        visited.add(i)
        for j, relation, weight in islice(
            index.neighbors(i, False, plan=plan),
            config.graph_neighbors,
        ):
            if stages is not None:
                stages["expanded"].add(j)
            if j in visited or j in direct:
                continue
            support = strength * source * weight
            if support > values.get(j, 0):
                values[j] = support
                paths[j] = (*paths[i], relation, j)
                if len(paths[j]) // 2 < config.graph_hops:
                    frontier[j] = support
                else:
                    frontier.pop(j, None)
    # Rank consecutive, independently retrieved turns together. Do not
    # propagate that bonus along a path or across a session boundary.
    for i in direct:
        before, after = (
            direct[j]
            if j in direct and index.turns[j].session == index.turns[i].session
            else 0
            for j in (i - 1, i + 1)
        )
        values[i] += strength * (before + max(before, after)) / 3

    return select_sources(index, config, values, paths, direct, plan, weights)


def select_sources(index, config, values, paths, direct, plan, weights):
    targets = plan.targets
    personal = targets == {"user"}

    def score(i):
        speaker = 1.0 if index.speakers[i] in targets else 0.45
        if personal:
            speaker = 1.0 if index.speakers[i] == "user" else 0.22
            if index.speakers[i] == "user" and _PERSON.search(index.turns[i].text):
                speaker *= 1.3
        return values[i] * speaker * (weights[i] if weights is not None else 1.0)

    scores = {i: score(i) for i in values}
    common = set()
    if plan.many and len(targets) > 1:
        for i in values:
            for name in index.entities.get(i, ()):
                if targets <= {
                    index.speakers[j] for j in index.mentions[name] if j in values
                }:
                    common.add(i)
                    break
    sessions = Counter()
    speakers = set()

    def priority(i):
        # Prefer a specifically requested relation over an equally close
        # digression. This selection bonus is never propagated again.
        relation = len(paths[i]) > 1 and paths[i][-2] == "followup"
        benefit = 1.25 if relation else 1.0
        if plan.many:
            if i in common:
                benefit *= 1.25
            if (
                len(targets) > 1
                and index.speakers[i] in targets
                and index.speakers[i] not in speakers
            ):
                benefit *= 1.35
            penalty = 0.3 if personal else 0.05
            benefit /= 1 + penalty * sessions[index.turns[i].session]
        return scores[i] * benefit, -i

    pending = set(values)
    picks = []
    linked = 0
    while pending:
        i = max(pending, key=priority)
        pending.remove(i)
        if len(paths[i]) > 1:
            linked += 1
            if linked >= config.graph_max_sources:
                pending.intersection_update(direct)
        picks.append((i, scores[i], paths[i]))
        speakers.add(index.speakers[i])
        sessions[index.turns[i].session] += 1
        if len(picks) == config.recall_limit:
            break
    return picks
