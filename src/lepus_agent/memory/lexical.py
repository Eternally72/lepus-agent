"""Filter weak lexical seeds before automatic memory expansion."""

from lepus_agent.shared.lexical import terms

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


def weak_overlap(words: set[str], content: str, aliases: list[str]) -> bool:
    """A lone generic word in a longer query shouldn't start automatic expansion."""
    if len(words) < 2 or not (words & _GENERIC):
        return False
    matches = words.intersection(terms(" ".join([content, *aliases])))
    return len(matches) == 1 and matches <= _GENERIC and matches.isdisjoint(aliases)
