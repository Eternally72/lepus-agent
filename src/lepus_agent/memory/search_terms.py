"""Literal FTS5 expressions shared by the two physically separate search indexes."""

from lepus_agent.shared.lexical import query_terms, terms

_FILLER = frozenset(
    terms(
        "the and or is are was were be been being do does did am has have had can would could will should "
        "this that these those my me our we your you they them he his she her it its "
        "of in to from on at by with for as an what which who why where when how please "
        "going try want recommend recommendations suggest suggestions ideas looking some good best any "
        "help like ways creative making without about after before into more than other that when "
        "活动 项目 安排 任务 计划 问题 方案 内容 记录 工作 资料 文件 推荐 建议"
    )
)


def keywords(text: str, *, literal: bool = False) -> list[str]:
    words = query_terms(text)
    selected = [w for w in words if w not in _FILLER]
    if literal and not words:
        words = list(dict.fromkeys(terms(text)))[:64]
    return selected or words


def match(text: str, *, literal: bool = False) -> str:
    """Keep FTS syntax out of both queries. A local search also accepts single words."""
    return " OR ".join(f'"{w}"' for w in keywords(text, literal=literal))


def history_tokens(text: str) -> str:
    words = terms(text)
    # Keep the usual bigrams for ranking and allow users to look up one Han character.
    singles = dict.fromkeys(
        c for w in words if len(w) == 2 for c in w if "\u3400" <= c <= "\u9fff"
    )
    return " ".join([*words, *singles])
