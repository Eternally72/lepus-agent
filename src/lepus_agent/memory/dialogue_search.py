"""Search a bounded dialogue frontier before allocating context slots."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import islice
from typing import TYPE_CHECKING

from .policy import RetrievalConfig
from .slots import Slots

if TYPE_CHECKING:
    from .dialogue import DialogueRanker


_CURRENT_OR_FUTURE = re.compile(
    r"\b(?:now|currently|current|recent\w*|latest|last|today|tomorrow|next|plan(?:s|ning)? to)\b"
    r"|现在|当前|最近|最新|上次|打算|计划要|明天|下次"
)
_INVENTORY = re.compile(
    r"\b(?:all|both|each|ever|list|how many|total|combined|in common|different|used to)\b"
    r"|\b(?:what|which) (?:are|were|(?!does\b)[a-z]{3,}s)\b|分别|哪些|以前|曾经|一共|总计|总共|多少|都去过|列出"
)


_PERSON = re.compile(r"\b(?:i|my)\b|我", re.IGNORECASE)
_SELF_REPORT = re.compile(r"\b(?:i|my|we|our|me)\b|我", re.IGNORECASE)
_EPISODE = re.compile(
    r"\b(?:yesterday|last|ago|since|recently|weekend|week|month|year|(?:19|20)\d{2})\b"
    r"|昨天|上周|上个月|去年|上次|之前|[天周月年]前|\d{4}年",
    re.IGNORECASE,
)
_COMPARE = re.compile(
    r"\b(?:both|each|same|shared|in common|compare|common to)\b|共同|各自|都|相同|分别"
)


@dataclass(frozen=True)
class SearchPlan:
    targets: frozenset[str]
    many: bool
    historical: bool
    topic: str | None
    follow: tuple[str, ...]
    compare: bool
    slots: Slots

    @property
    def collect(self) -> bool:
        return self.compare or (self.historical and len(self.targets) == 1)

    @property
    def prefer_replies(self) -> bool:
        # Elapsed time needs independent event anchors. A conversational
        # reply or session opener may be a later reaction to either event.
        return bool(self.topic and not self.slots.duration)


def comparison(text: str) -> bool:
    return bool(_COMPARE.search(text) and not _CURRENT_OR_FUTURE.search(text))


def inventory(text: str) -> bool:
    return bool(_INVENTORY.search(text) and not _CURRENT_OR_FUTURE.search(text))


def followup_terms(question: str) -> tuple[str, ...]:
    """Expand a reported action only when a seed confirms the predicate."""
    if re.search(r"\b(?:recommend\w*|suggest\w*|advice)\b|推荐|建议", question):
        return ("recommend", "suggest", "推荐", "建议")
    return ()


@dataclass
class _Pool:
    """Query-local candidates. Only direct matches can start a second search."""

    direct: dict[int, float]
    values: dict[int, float] = field(init=False)
    paths: dict[int, tuple[int | str, ...]] = field(init=False)
    partners: dict[int, set[int]] = field(default_factory=dict)

    def __post_init__(self):
        self.values = self.direct.copy()
        self.paths = {i: (i,) for i in self.direct}


def _supplement(index, config, plan, pool: _Pool, words, residual, stages):
    """Fill one shortlist. New matches never seed another search."""
    if not plan.collect:
        return

    direct, values = pool.direct, pool.values
    partners = defaultdict(set)
    extra = {i: v for i, v in residual.items() if i not in values}
    origins = {}
    strength = min(1.0, config.graph_weight)
    probes = 0
    for i in sorted(direct, key=lambda n: (-direct[n], n)):
        if probes == config.graph_seeds:
            break
        if index.speakers[i] not in plan.targets:
            j = i + 1
            if (
                j not in values
                and j not in extra
                and j < len(index.turns)
                and index.turns[i].session == index.turns[j].session
                and index.speakers[j] in plan.targets
                and index.turns[i].text.rstrip().endswith(("?", "？"))
            ):
                probes += 1
                extra[j] = strength * direct[i]
                origins[j] = (i, "adjacent", j)
            continue
        probes += 1
        links = index.topic_links(i, plan.targets, words)
        for j, _ in links.most_common(config.graph_neighbors):
            if j not in values and j not in extra:
                extra[j] = strength * direct[i]
                origins[j] = (i, "topic_link", j)
            if index.speakers[j] != index.speakers[i]:
                partners[i].add(j)
                partners[j].add(i)

    chosen = sorted(extra, key=lambda n: (-extra[n], n))[: config.candidate_limit]
    # A new session or an indirect mention is useful for discovery, but is
    # insufficient on its own to evict an answer from a full shortlist.
    slots = min(config.recall_limit, config.max_sources)
    withheld = set()
    if len(values) + len(chosen) > slots:
        covered = {index.speakers[i] for i in values}
        for j in chosen:
            if index.speakers[j] not in covered or not words.isdisjoint(index.words[j]):
                continue
            if plan.topic and not plan.slots.relatives.isdisjoint(index.words[j]):
                continue
            if j in origins and origins[j][1] == "adjacent":
                continue
            if slots > 1 and any(
                not words.isdisjoint(index.words[i]) for i in partners.get(j, ())
            ):
                continue
            withheld.add(j)
    if stages is not None:
        stages["supplemental"] = set(chosen)
        stages["withheld"] = withheld
    for j in chosen:
        if j in withheld:
            continue
        values[j] = extra[j]
        if j in origins:
            pool.paths[j] = origins[j]
        else:
            pool.paths[j] = (j,)
            direct[j] = extra[j]
    for i, related in partners.items():
        if i in values and (available := related.intersection(values)):
            pool.partners[i] = available


def _expand(index, config, plan, pool: _Pool, stages):
    """Bound search separately from injection. Visit each predecessor once."""
    direct, values, paths = pool.direct, pool.values, pool.paths
    frontier = direct.copy()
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


def explore(
    index: DialogueRanker,
    config: RetrievalConfig,
    values: dict[int, float],
    plan: SearchPlan,
    weights,
    stages,
    words: set[str],
    residual: dict[int, float],
):
    pool = _Pool(values)
    _expand(index, config, plan, pool, stages)
    _supplement(index, config, plan, pool, words, residual, stages)
    strength = min(1.0, config.graph_weight)
    direct = pool.direct
    # Rank consecutive, independently retrieved turns together. Do not
    # propagate that bonus along a path or across a session boundary.
    for i in direct:
        before, after = (
            direct[j]
            if j in direct and index.turns[j].session == index.turns[i].session
            else 0
            for j in (i - 1, i + 1)
        )
        pool.values[i] += strength * (before + max(before, after)) / 3
        if (
            plan.collect
            and plan.prefer_replies
            and before
            and index.speakers[i] in plan.targets
            and index.speakers[i - 1] != index.speakers[i]
            and index.turns[i - 1].text.rstrip().endswith(("?", "？"))
            and not words.isdisjoint(index.words[i - 1])
        ):
            pool.values[i] += strength * before * 2 / 3

    return _select_sources(index, config, plan, pool, weights, words)


def _select_sources(index, config, plan, pool: _Pool, weights, words):
    values, paths, partners = pool.values, pool.paths, pool.partners
    targets = plan.targets
    personal = targets == {"user"}

    def score(i):
        speaker = 1.0 if index.speakers[i] in targets else 0.45
        if personal:
            speaker = 1.0 if index.speakers[i] == "user" else 0.22
            if index.speakers[i] == "user" and _PERSON.search(index.turns[i].text):
                speaker *= 1.3
        elif plan.collect and index.speakers[i] in targets:
            text = index.turns[i].text
            speaker *= plan.slots.weight(text, index.words[i])
            if _SELF_REPORT.search(text):
                speaker *= 1.3
                if plan.prefer_replies and (
                    not i
                    or index.turns[i - 1].session != index.turns[i].session
                    or index.turns[i - 1].text.rstrip().endswith(("?", "？"))
                ):
                    speaker *= 1.35
                if (
                    plan.historical
                    and len(values) > config.recall_limit
                    and _EPISODE.search(text)
                ):
                    speaker *= 1.35
            elif text.rstrip().endswith(("?", "？")):
                speaker *= 0.15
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
    selected = set()
    uncovered = set(words)
    mentioned = defaultdict(list)
    details = (
        {i: index.details(i, words) for i in values}
        if plan.collect and plan.prefer_replies
        else {}
    )
    followups = defaultdict(set)
    # A / question / A can describe two parts of a single event. Only pair
    # independently available sources, never create a new retrieval path.
    if plan.prefer_replies and not plan.many and plan.slots.detail:
        for i in values:
            if (
                i - 2 in values
                and index.speakers[i] in targets
                and index.speakers[i] == index.speakers[i - 2] != index.speakers[i - 1]
                and index.turns[i].session
                == index.turns[i - 1].session
                == index.turns[i - 2].session
                and index.turns[i - 1].text.rstrip().endswith(("?", "？"))
            ):
                followups[i].add(i - 2)
                followups[i - 2].add(i)

    def priority(i):
        # Prefer a specifically requested relation over an equally close
        # digression. This selection bonus is never propagated again.
        relation = len(paths[i]) > 1 and paths[i][-2] == "followup"
        benefit = 1.25 if relation else 1.0
        if i in followups and not followups[i].isdisjoint(selected):
            benefit *= 1.55
        if plan.many:
            if details.get(i) and any(
                details[i] <= prior for prior in mentioned[index.speakers[i]]
            ):
                benefit *= 0.5
            if (
                plan.collect
                and selected
                and index.speakers[i] in targets
                and not uncovered.isdisjoint(index.words[i])
            ):
                benefit *= 1.5
            if i in partners and not partners[i].isdisjoint(selected):
                benefit *= 2.0
            elif i in common or i in partners:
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
        selected.add(i)
        if i in details:
            mentioned[index.speakers[i]].append(details[i])
        uncovered.difference_update(index.words[i])
        if len(paths[i]) > 1:
            linked += 1
            if linked >= config.graph_max_sources:
                pending.intersection_update(pool.direct)
        picks.append((i, scores[i], paths[i]))
        speakers.add(index.speakers[i])
        sessions[index.turns[i].session] += 1
        if len(picks) == config.recall_limit:
            break
    return picks
