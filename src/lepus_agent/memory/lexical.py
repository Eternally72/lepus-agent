"""Shared lexical analysis for SQLite FTS5 indexing and queries."""

import re
import unicodedata

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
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


def query_terms(query: str) -> list[str]:
    words = dict.fromkeys(t for t in terms(query) if len(t) > 1 and t not in _COMMON)
    return list(words)[:64]


def match_query(query: str) -> str:
    # Only send literal terms to MATCH, never the original operator syntax.
    return " OR ".join(f'"{t}"' for t in query_terms(query))


def weak_overlap(words: set[str], content: str, aliases: list[str]) -> bool:
    """A lone generic word in a longer query shouldn't start automatic expansion."""
    if len(words) < 2 or not (words & _GENERIC):
        return False
    matches = words.intersection(terms(" ".join([content, *aliases])))
    return len(matches) == 1 and matches <= _GENERIC and matches.isdisjoint(aliases)
