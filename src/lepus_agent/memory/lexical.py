"""Shared lexical analysis for SQLite FTS5 indexing and queries."""

import re
import unicodedata

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_COMMON = frozenset(
    [
        "什么",
        "怎么",
        "为什么",
        "为什",
        "么是",
        "如何",
        "哪个",
        "哪些",
        "我们",
        "可以",
        "之前",
        "现在",
        "记得",
        "帮我",
        "请问",
        "这个",
        "一个",
        "使用",
    ]
)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def terms(text: str) -> list[str]:
    result = []
    for word in _WORD.findall(normalize(text)):
        if len(word) > 1 and "\u3400" <= word[0] <= "\u9fff":
            result.extend(word[i : i + 2] for i in range(len(word) - 1))
        else:
            result.append(word)
    return result


def match_query(query: str) -> str:
    # Only send literal terms to MATCH, never the original operator syntax.
    words = dict.fromkeys(t for t in terms(query) if len(t) > 1 and t not in _COMMON)
    return " OR ".join(f'"{t}"' for t in list(words)[:64])
