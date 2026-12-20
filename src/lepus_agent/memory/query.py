"""Plan bounded traversal from the question and visible lexical hits only."""

import re
from dataclasses import dataclass, replace

from lepus_agent.shared.lexical import normalize, query_terms, terms

from .identifiers import (
    IDENTIFIER,
    record_text,
    reference_anchor,
    single_identifier,
)
from .policy import RetrievalConfig
from .store import Memory

# A relationship word can be a preposition in a response instruction,
# or part of the name of a document or field.
_FIELD = re.compile(
    r"(?:请你?|仅|只|严格|务必)依据(?=[^，。！？；,!?;\n]{1,64}(?:回答|作答|回复|解答))|"
    r"(?:(?:没有|缺少|缺乏|无)(?:充分|足够|明确|可靠)?依据|依据不足)(?=时|就|则|的话|请)|"
    r"(?:原因|依赖(?!的|哪)|依据|证据|前置|背景资料|相关资料|关联事件)"
    r"(?=[^，。！？,?;\n]{0,12}(?:[编柜卷册架单]号|登记号|谁(?:签|登记)|放在|存放))|"
    r"\b(?:cause|dependency|evidence|background|incident) "
    r"(?:report|file|form|list|log)\b(?=.{0,12}\b(?:number|code|id)\b)|"
    r"\b(?:who (?:signed|filed)|where (?:is|was)) (?:the )?"
    r"(?:cause|dependency|evidence|background|incident) (?:report|file|form|list|log)\b"
)
_DOCUMENT = re.compile(
    r"文件|文书|材料|单据|凭证|\b(?:documents?|paperwork|records?)\b"
)

_ROUTES = (
    (
        "dependency",
        "depends_on",
        2,
        re.compile(
            r"前置|先决|依赖|依靠|上游|先(?:要|得)?满足|需要先|必须先|必要条件|"
            r"关卡|(?:之|以)前(?:需要|要|必须)|卡在|(?:往下|向上)查一层|"
            r"\b(?:prerequisites?|preconditions?|dependenc(?:y|ies)|depends? (?:on|upon)|"
            r"rel(?:y|ies) on|upstream|required (?:for|by)|blocking|"
            r"(?:must|needs? to) happen before)\b"
        ),
    ),
    (
        "cause",
        "caused_by",
        2,
        re.compile(
            r"为什么|为何|原因|根因|因为|缘由|导致|引起|触发|来龙去脉|因什么|出在哪|"
            r"\b(?:why|causes?|caused|reasons?|triggered|led to|account for|"
            r"(?:fault|defect|issue|problem) behind)\b"
        ),
    ),
    (
        "evidence",
        "supports",
        1,
        re.compile(
            r"证据|依据|佐证|支持材料|支撑|证明|凭什么|"
            r"\b(?:evidence|supports?|supporting|proof|corroborates?|substantiate|prove)\b"
        ),
    ),
    (
        "event",
        "related_event",
        2,
        re.compile(
            r"关联事件|相关事件|相关活动|关联活动|前后发生|相关经历|"
            r"时间线|还原(?=.{0,24}经过)|"
            r"\b(?:timeline|(?:related|connected|associated) (?:events?|incidents?|activities))\b"
        ),
    ),
    (
        "entity",
        "same_entity",
        1,
        re.compile(
            r"相关信息|相关资料|背景资料|概况|所有信息|详细介绍|了解一下|"
            r"\b(?:overview|background|tell me about|details about|information about|"
            r"(?:another|other) edition)\b"
        ),
    ),
)
_FILLER = frozenset(
    terms(
        "what who where when are the does do for to is it how did was were which on of and in about "
        "that this can you please tell me with from have has any its "
        "需要 哪些 相关 有关 还有 条件 什么 这个 那个 哪个 有什么 请问 记录 项目 服务 问题"
    )
)


@dataclass(frozen=True)
class GraphPlan:
    seeds: tuple[Memory, ...] = ()
    hops: int = 0
    intent: str | None = None
    relations: tuple[str, ...] = ()
    skipped: str | None = None
    ignored: frozenset[int] = frozenset()
    mismatched: frozenset[int] = frozenset()
    neighbor_hints: tuple[int, ...] = ()
    continuation: tuple[str, ...] = ()
    reference_anchor: str | None = None


def _routes(text: str) -> tuple[str, tuple[str, ...], int, set[str]]:
    """Choose at most two distinct relations in question order."""
    subject = _FIELD.sub(" ", text)
    matches = []
    for intent, relation, depth, pattern in _ROUTES:
        if match := pattern.search(subject):
            matches.append((match.start(), intent, relation, depth, pattern))
    matches.sort(key=lambda m: m[0])
    for *_, pattern in matches:
        subject = pattern.sub(" ", subject)
    anchors = set(query_terms(subject)) - _FILLER
    if not matches:
        return "direct", (), 0, anchors
    if len(matches) > 1:
        # A follow-up such as "..., why was it denied?" describes the path,
        # not a new lexical seed. Keep the full query for ID comparisons.
        if not IDENTIFIER.search(text):
            main = re.split(r"[,，;；]", subject, maxsplit=1)[0]
            anchors = (set(query_terms(main)) - _FILLER) or anchors
        return "mixed", tuple(m[2] for m in matches[:2]), 2, anchors
    _, intent, relation, depth, _ = matches[0]
    return intent, (relation,), depth, anchors


def is_relational(query: str) -> bool:
    """Reuse the same intent cues before applying direct-only restrictions."""
    return bool(_routes(query)[1])


def plan_graph(
    query: str, direct: list[Memory], mode: str, history: bool, config: RetrievalConfig
) -> GraphPlan:
    if mode == "off":
        return GraphPlan(skipped="disabled")
    if history:
        return GraphPlan(skipped="history")
    if not config.graph_weight:
        return GraphPlan(skipped="zero_weight")
    if not direct:
        return GraphPlan(skipped="no_seeds")
    if mode == "on":
        return GraphPlan(tuple(direct[: config.graph_seeds]), config.graph_hops)

    text = normalize(query)
    intent, relations, depth, anchors = _routes(text)
    identifier = single_identifier(text)
    # A single explicit code scopes direct hits only. Linked evidence often
    # doesn't repeat the code. Comparisons can mention multiple distinct IDs.
    excluded = set()
    neighbor_hints = []
    overlap = {}
    for item in direct:
        content = record_text(item)
        overlap[item.rowid] = len(anchors.intersection(terms(content)))
        if identifier:
            codes = IDENTIFIER.findall(content)
            if identifier not in codes:
                excluded.add(item.rowid)
            if not codes and overlap[item.rowid]:
                neighbor_hints.append(item.rowid)
    direct = [m for m in direct if m.rowid not in excluded]
    # Keep the original pool if no candidate identifies a subject. Otherwise
    # matches on the cue or filler alone should not crowd out the path.
    best = max((overlap[m.rowid] for m in direct), default=0)
    ignored = excluded.union(n for n, count in overlap.items() if best and not count)
    plan = GraphPlan(
        intent=intent,
        relations=relations,
        ignored=frozenset(ignored),
        mismatched=frozenset(excluded),
        neighbor_hints=tuple(neighbor_hints),
    )
    if not direct:
        reason = "identifier_mismatch" if any(overlap.values()) else "weak_seeds"
        return replace(plan, skipped=reason)
    if relations:
        if not best:
            return replace(plan, skipped="weak_seeds")
        seeds = [m for m in direct if overlap[m.rowid] == best][: config.graph_seeds]
        hops = min(depth, config.graph_hops)
        # A document behind a prerequisite can justify or explain it.
        continuation = ()
        if intent == "dependency" and hops > 1 and _DOCUMENT.search(text):
            continuation = ("depends_on", "supports", "caused_by")
        anchor = None
        if intent in {"dependency", "cause", "evidence"}:
            anchor = reference_anchor(text)
        return replace(
            plan,
            seeds=tuple(seeds),
            hops=hops,
            continuation=continuation,
            reference_anchor=anchor,
        )

    # A bare, unambiguous topic can benefit from one hop of context. A full
    # statement, question or weak event association is not a topic lookup.
    if len(direct) == 1 and re.fullmatch(r"[\w-]{2,80}", text) and text not in _FILLER:
        item = direct[0]
        content = normalize(item.content).rstrip("。.!！")
        if content != text and (text in item.aliases or content.startswith(text)):
            return replace(
                plan,
                seeds=(item,),
                hops=1,
                intent="topic",
                relations=("same_entity", "depends_on", "caused_by", "supports"),
            )
    return replace(plan, skipped="direct")
