"""Local, read-only evidence selection for ordered conversation imports."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import islice

from lepus_agent.shared.lexical import normalize, query_terms, terms

from .dialogue_search import SearchPlan, comparison, explore, followup_terms, inventory
from .policy import RetrievalConfig
from .slots import Slots, reports_event

type Similarity = Callable[[str], Mapping[int, float]]


@dataclass(frozen=True)
class DialogueTurn:
    """One source, in transcript order. Session is local to this transcript."""

    session: str
    speaker: str
    text: str


@dataclass(frozen=True)
class Evidence:
    index: int
    score: float
    lexical_rank: int | None
    similarity: float | None
    path: tuple[int | str, ...]


_COMMON = frozenset(
    terms(
        """about after also am an and are as at be been before being but by can could
    did do does doing for from get had has have he her here him his how in into is it its
    just like me my of on or our she should so some than that the their them then there
    they this to was we were what when where which who why will with would you your"""
    )
)
_NAME = re.compile(r"\b[A-Z][\w-]{2,}\b|[《“「]([^》”」\n]{2,32})[》”」]")
_MANY = re.compile(
    r"\b(?:both|each|all|different|list|how many|how much|and|what (?:are|were|\w+s))\b"
    r"|哪些|各自|分别|多少|总共|列出"
)
_RECOMMEND = re.compile(
    r"\b(?:recommend\w*|suggest\w*|advice|ideas|tips|should i|can i|could i|for me)\b"
    r"|建议|推荐|适合我|给我出"
)
_REPLY = re.compile(
    r"\bdid you (?:previously )?(?:recommend|suggest|advise|say|list|tell|mention)\b|"
    r"\byou (?:had |once |previously )?(?:told|said|gave|recommended|suggested|provided|listed|mentioned)"
    r"|\b(?:read|used|tried|watched|took|visited)\b.*\b(?:advice|suggestion|recommendation)\b"
    r"|\b(?:we (?:discussed|talked)|your (?:list|advice|suggestion))\b|你(?:之前|曾经|上次)(?:说|提|推荐)"
)
_PERSONAL = re.compile(
    r"\b(?:my|i (?:am|have|like|love|hate|enjoy|prefer|need|want|can.t|don.t)|i['’]m)\b"
    r"|我(?:的|喜欢|偏好|需要|不|希望)"
)
_PREFERENCE = re.compile(
    r"\b(?:i (?:really )?(?:prefer|love|hate|enjoy|dislike|avoid)|my favou?rite|"
    r"as an? (?:aspiring|avid)|i['’]m (?:allergic|a fan))\b|我(?:更?喜欢|偏好|不喜欢|讨厌|最爱)"
)
_REVISIT = re.compile(
    r"\b(?:previous|earlier|past|last) (?:chat|conversation|discussion)\b|"
    r"(?:上次|之前|前面)(?:的)?(?:聊天|对话|讨论)"
)


def asks_for_suggestions(query: str) -> bool:
    text = normalize(query)
    return bool(_RECOMMEND.search(text) and not _REPLY.search(text))


def exploratory(query: str) -> bool:
    """Open-ended advice can use a nearby paraphrase. Looking up a prior answer cannot."""
    text = normalize(query)
    return not _REPLY.search(text) and bool(
        _RECOMMEND.search(text)
        or re.search(
            r"\b(?:ways|how (?:can|could) i|what are some)\b|有哪些|有什么|怎么做", text
        )
    )


def _stem(word: str) -> str:
    # Only stem English words. Keep identifiers, dates and short names intact.
    if len(word) > 4 and word.isascii() and word.isalpha():
        if word.endswith("ies"):
            return word[:-3] + "y"
        if word.endswith("ing") and len(word) > 5:
            root = word[:-3]
            return root[:-1] if root[-1] == root[-2] else root
        if word.endswith("ed") and len(word) > 5:
            return word[:-2]
        if word.endswith("s") and not word.endswith(("ss", "us", "is")):
            return word[:-1]
    return word


def _ordered(scores: Mapping[int, float], limit: int) -> list[int]:
    return sorted(scores, key=lambda i: (-scores[i], i))[:limit]


def _similarities(raw, count: int):
    return {
        i: s
        for i, s in (raw or {}).items()
        if type(i) is int and 0 <= i < count and 0.30 <= s <= 1.00001
    }


class DialogueRanker:
    def __init__(self, turns: Sequence[DialogueTurn]):
        self.turns = tuple(turns)
        self.speakers = tuple(normalize(t.speaker) for t in turns)
        self.people = set(self.speakers) - {"user", "assistant"}
        self.personal = {
            i
            for i, turn in enumerate(turns)
            if self.speakers[i] == "user" and _PERSONAL.search(normalize(turn.text))
        }
        self.postings = defaultdict(list)
        self.entities = defaultdict(list)
        self.preferences = defaultdict(list)
        self.words = []
        counts = []
        mentions = defaultdict(list)
        for i, turn in enumerate(turns):
            if self.speakers[i] == "user" and _PREFERENCE.search(normalize(turn.text)):
                self.preferences[turn.session].append(i)
            counter = Counter(_stem(w) for w in terms(turn.text) if len(w) > 1)
            counts.append(counter)
            self.words.append(frozenset(counter))
            for name in sorted(
                {normalize(m[1] or m[0]) for m in _NAME.finditer(turn.text)}
            ):
                if name not in self.people and name not in _COMMON:
                    mentions[name].append(i)
        # Common names are hubs, not discriminating links. Bound the fan-out
        # before materializing edges and never persist inferred relationships.
        self.mentions = {}
        for name, group in mentions.items():
            if 2 <= len(group) <= 6:
                self.mentions[name] = tuple(group)
                for i in group:
                    self.entities[i].append(name)
        mean = sum(c.total() for c in counts) / max(1, len(counts)) or 1
        for i, counter in enumerate(counts):
            discount = 1.2 * (0.25 + 0.75 * counter.total() / mean)
            for word, tf in counter.items():
                self.postings[word].append((i, tf * 2.2 / (tf + discount)))

    def _lexical(self, words: set[str] | frozenset[str]) -> Counter:
        scores = Counter()
        for word in sorted(words):
            docs = self.postings.get(word, ())
            idf = math.log((len(self.turns) + 1) / (len(docs) + 0.5))
            for i, weight in docs:
                scores[i] += idf * weight
        return scores

    def _uncovered(self, pool, eligible, targets, words):
        """Find missing topics or sessions for each requested speaker."""
        sessions = set()
        covered = defaultdict(set)
        for i in pool:
            speaker = self.speakers[i]
            sessions.add((speaker, self.turns[i].session))
            covered[speaker].update(words.intersection(self.words[i]))
        missing = {speaker: words - covered[speaker] for speaker in targets}
        for i in eligible - pool:
            speaker = self.speakers[i]
            if speaker in targets and (
                (speaker, self.turns[i].session) not in sessions
                or not missing[speaker].isdisjoint(self.words[i])
            ):
                yield i

    def details(self, i: int, words: set[str]) -> frozenset[str]:
        return self.words[i] - _COMMON - self.people - words - {"yes"}

    def topic_links(self, i: int, targets: frozenset[str], query_words: set[str]):
        """Look up distinctive new terms without sending a turn to a scorer."""
        links = Counter()
        overlap = Counter()
        for word in sorted(self.words[i] - query_words - self.people - _COMMON):
            docs = self.postings[word]
            if not 2 <= len(docs) <= 6 or not word.isalpha():
                continue
            if word.isascii() and len(word) < 4:
                continue
            for j, weight in docs:
                if (
                    self.speakers[j] in targets
                    and self.turns[j].session != self.turns[i].session
                ):
                    links[j] += weight / len(docs)
                    overlap[j] += 1
        return Counter(
            {
                j: score
                for j, score in links.items()
                if overlap[j] >= 2 or self.speakers[i] != self.speakers[j]
            }
        )

    def neighbors(self, i: int, recommend: bool, *, plan: SearchPlan | None = None):
        if recommend:
            for j in reversed(self.preferences.get(self.turns[i].session, ())):
                if j != i:
                    yield j, "user_preference", 1.0
        linked = dict.fromkeys(
            j
            for name in self.entities.get(i, ())
            for j in self.mentions[name]
            if j != i
        )
        if plan:
            for word in sorted(self.words[i].intersection(plan.follow)):
                # A common verb by itself would connect unrelated conversations.
                if len(self.postings[word]) > 6:
                    continue
                for j, _ in self.postings[word]:
                    if (
                        self.turns[i].session != self.turns[j].session
                        and self.speakers[i] != self.speakers[j]
                        and self.speakers[j] in plan.targets
                    ):
                        yield j, "followup", 1.0
                        linked.pop(j, None)
            # Reserve one place so a full window of replies can't hide every name.
            cross = next(
                (j for j in linked if self.turns[i].session != self.turns[j].session),
                None,
            )
            if cross is not None:
                linked.pop(cross)
                yield cross, "shared_entity", 0.68
        for direction in (-1, 1):
            for distance in (1, 2):
                j = i + direction * distance
                if (
                    not 0 <= j < len(self.turns)
                    or self.turns[i].session != self.turns[j].session
                ):
                    break
                yield j, "adjacent", 1.0 if distance == 1 else 0.56
        for j in linked:
            yield j, "shared_entity", 0.68

    def plan(self, query: str) -> SearchPlan | None:
        """Use only the question and speaker metadata, never evidence labels."""
        question = normalize(query)
        if asks_for_suggestions(question):
            return None
        raw = set(query_terms(question))
        targets = self.people & raw
        targets.update(
            name
            for name in self.people
            if name in question and re.fullmatch(r"[\u3400-\u9fff]{2,20}", name)
        )
        past = inventory(question)
        topic = None
        if targets:
            if not raw - targets - _COMMON:
                return None
            # Use only query terms in the extra local embedding. Retrieved
            # entities and dialogue text stay inside the in-memory index.
            if re.search(r"[\u3400-\u9fff]", question):
                topic = question
                for name in sorted(targets, key=lambda n: (-len(n), n)):
                    topic = topic.replace(name, "我")
            else:
                topic = " ".join("I" if w in targets else w for w in terms(question))
        elif (
            past
            and "user" in self.speakers
            and not _REPLY.search(question)
            and not _REVISIT.search(question)
            and re.search(r"\b(?:i|my)\b|我", question)
        ):
            targets = {"user"}
        else:
            return None
        compare = len(targets) > 1 and comparison(question)
        return SearchPlan(
            frozenset(targets),
            past or compare or bool(_MANY.search(question)),
            past,
            topic,
            followup_terms(question),
            compare,
            Slots.parse(question),
        )

    def select(
        self,
        query: str,
        config: RetrievalConfig,
        *,
        graph: bool,
        plan: SearchPlan | None = None,
        refine: Similarity | None = None,
        similarities: Mapping[int, float] | None = None,
        weights: Sequence[float] | None = None,
        stages: dict[str, set[int]] | None = None,
    ) -> list[Evidence]:
        raw = set(query_terms(query))
        question = normalize(query)
        targets = plan.targets if plan else self.people & raw
        reply = bool(_REPLY.search(question))
        recommend = asks_for_suggestions(question)
        words = {_stem(w) for w in raw - targets - _COMMON}
        bm25 = self._lexical(words)
        ranks = {i: k for k, i in enumerate(_ordered(bm25, config.candidate_limit), 1)}
        peak = max(bm25.values(), default=1.0)
        dense = _similarities(similarities, len(self.turns))
        top = max(dense.values(), default=1.0)
        pool = set(ranks).union(_ordered(dense, config.candidate_limit))
        if stages is not None:
            stages.update(direct=pool, expanded=set())
        if plan is not None:
            focused = {}
            if refine and plan.topic:
                focused = _similarities(refine(plan.topic), len(self.turns))
                refined = set(_ordered(focused, config.candidate_limit))
                if stages is not None:
                    stages["refined"] = refined
                pool = pool | refined

            def relevance(i):
                return (dense.get(i, 0) + focused.get(i, 0)) / (
                    2 if focused else 1
                ) + 0.4 * bm25[i] / peak

            residual = {}
            if plan.collect:
                # A name alone can dominate the original cosine. Prefer the
                # name-free query or lexical evidence for the second pass.
                eligible = set(bm25).union(focused if refine and plan.topic else dense)
                family = (
                    self._lexical(plan.slots.relatives) if plan.topic else Counter()
                )
                peak_family = max(family.values(), default=1.0)
                eligible.update(family)
                missing = set(self._uncovered(pool, eligible, targets, words))
                # Another event may be in an already represented session.
                # Reuse existing similarities. The usual topic gate still
                # prevents a name-only result from evicting a direct answer.
                if plan.topic and plan.historical:
                    missing.update(
                        i
                        for i in dense
                        if i not in pool
                        and self.speakers[i] in targets
                        and reports_event(self.turns[i].text)
                    )
                residual = {
                    i: relevance(i) + 0.35 * family[i] / peak_family for i in missing
                }
            values = {i: relevance(i) for i in pool}
            picks = explore(
                self, config, values, plan, weights, stages, words, residual
            )
            return [
                Evidence(i, value, ranks.get(i), dense.get(i), path)
                for i, value, path in picks
            ]
        score = {}
        for i in pool:
            semantic = max(0.0, dense.get(i, 0.0) - 0.25) / (top - 0.25)
            score[i] = bm25[i] / peak + semantic

        def adjust(i):
            speaker = 1.0 if not targets or self.speakers[i] in targets else 0.62
            if self.speakers[i] == "user" and not reply:
                speaker *= 1.55 if recommend and i in self.personal else 1.3
            return speaker * (1 if weights is None else weights[i])

        # A path is eligible only once its predecessor is in the selected set.
        # Strong direct hits keep their own provenance, even on graph ties.
        direct = {i: score[i] * adjust(i) for i in pool}
        paths = {i: (i,) for i in pool}
        candidates = dict(direct)
        many = bool(_MANY.search(question))
        result = []
        used = Counter()
        covered = set()
        selected = set()
        expanded = added = 0

        def priority(i):
            session = self.turns[i].session
            novelty = bool(words.intersection(self.words[i]) - covered)
            benefit = (
                (1.15 if novelty else 1.0) / (1 + 0.18 * used[session]) if many else 1.0
            )
            return candidates[i] * benefit, -i

        while candidates and len(result) < config.recall_limit:
            i = max(candidates, key=priority)
            value = candidates.pop(i)
            path = paths[i]
            if len(path) > 1:
                added += 1
                if added >= config.graph_max_sources:
                    candidates = {
                        j: v for j, v in direct.items() if j not in selected and j != i
                    }
                    paths = {j: (j,) for j in candidates}
            result.append(Evidence(i, value, ranks.get(i), dense.get(i), path))
            selected.add(i)
            used[self.turns[i].session] += 1
            covered.update(self.words[i])
            if (
                not graph
                or not config.graph_weight
                or added >= config.graph_max_sources
                or expanded >= config.graph_seeds
                or len(path) // 2 >= config.graph_hops
            ):
                continue
            expanded += 1
            for j, relation, weight in islice(
                self.neighbors(i, recommend), config.graph_neighbors
            ):
                if stages is not None:
                    stages["expanded"].add(j)
                if j in selected:
                    continue
                # Give a reply credit for the question it answers, without
                # applying the target speaker penalty to the parent twice.
                support = score.get(i, value) * weight
                boost = direct.get(j, 0) * (
                    1 - config.graph_weight
                ) + support * config.graph_weight * min(1.0, adjust(j))
                if boost > candidates.get(j, 0):
                    candidates[j] = boost
                    paths[j] = (*path, relation, j)
        return result
