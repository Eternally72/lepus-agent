"""Lexical seeds and rank fusion for automatic memory retrieval."""

import re

from lepus_agent.shared.lexical import normalize, terms

from .claims import qualified_choice, tentative_quote
from .store import Memory


def stem(word: str) -> str:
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


def fused_order(lexical, semantic, *, text_weight=1.0, vector_weight=1.0):
    """Reciprocal rank fusion. Keep lexical order on ties, then semantic order."""
    weights = {key: text_weight / (60 + rank) for key, rank in lexical.items()}
    for key, rank in semantic.items():
        weights[key] = weights.get(key, 0) + vector_weight / (60 + rank)
    return sorted(weights, key=weights.get, reverse=True)


def card_ranks(item: Memory, lexical, semantic_rank, reason):
    """Keep version and channel positions together when a candidate is pruned."""
    return {
        "id": item.id,
        "version": item.version,
        "lexical_rank": lexical.get(item.rowid),
        "semantic_rank": semantic_rank,
        "filtered": reason,
    }


_FUNCTION = frozenset(
    terms(
        "the and or is are was were be been being do does did am has have had can would could will should "
        "this that these those my me our we your you they them he his she her it its "
        "of in to from on at by with for as an what which who why where when how please"
    )
)
_LIGHT_VERBS = frozenset({"going", "try", "want"})
_GENERIC = frozenset(
    {
        "活动",
        "项目",
        "安排",
        "任务",
        "计划",
        "问题",
        "方案",
        "内容",
        "记录",
        "工作",
        "资料",
        "文件",
    }
)


def content_words(words: set[str]) -> set[str]:
    """Discard terms too weak to link two independently selected records."""
    return words - _FUNCTION - _LIGHT_VERBS - _GENERIC


_REQUEST = frozenset(
    terms(
        "recommend recommendations suggest suggestions ideas looking some good best any "
        "help like ways creative making without about after before into more than other that when 推荐 建议"
    )
)


def topic_words(words: set[str]) -> set[str]:
    """Rank past requests and advice by subject, not their common wording."""
    return content_words(words) - _REQUEST


def weak_overlap(words: set[str], content: str, aliases: list[str]) -> bool:
    """Only suppress matches supported exclusively by filler words."""
    subjects = content_words(words)
    if not subjects or subjects == words:
        return False
    matches = words.intersection(terms(" ".join([content, *aliases])))
    return (
        bool(matches) and matches.isdisjoint(subjects) and matches.isdisjoint(aliases)
    )


_FAVORITE = re.compile(
    r"\bmy (?:favou?rite|top pick|first choice)\b|我(?:最喜欢|最爱|首选)"
)


def prioritize_subjects(query: str, direct: list[Memory]) -> None:
    """Use specific subjects already in the lexical pool before generic field names."""
    if "项目" in query or "project" in query:

        def named(m: Memory) -> bool:
            return any(
                len(label) >= 2
                and (
                    f"{label}项目" in query
                    or re.search(
                        rf"\b(?:project {re.escape(label)}|{re.escape(label)} project)\b",
                        query,
                    )
                )
                for label in m.aliases
            )

        direct.sort(key=lambda m: not named(m))

    if not _FAVORITE.search(query):
        return

    def preferred(m: Memory) -> bool:
        return (
            m.kind == "preference"
            and any(len(name) >= 2 and name in query for name in m.aliases)
            and bool(_FAVORITE.search(normalize(m.content)))
            and not qualified_choice(m.content)
            and not tentative_quote(m.content, m.content)
        )

    direct.sort(key=lambda m: not preferred(m))
