"""Choose distinct L0 statements supported by different original turns."""

from collections.abc import Iterable

from lepus_agent.shared.lexical import normalize

from .store import Memory


def independent(
    rows: Iterable[tuple[Memory, str]], *, limit: int
) -> tuple[Memory, ...]:
    # A repeated statement may have several sources. Reassign a turn when it
    # is the only source of another statement, without ever counting it twice.
    type Key = tuple[str, float | None]
    by_text: dict[Key, dict[str, Memory]] = {}
    chosen: dict[str, Key] = {}

    def assign(text: Key, seen: set[str]) -> bool:
        for turn in by_text[text]:
            if turn in seen:
                continue
            seen.add(turn)
            if turn not in chosen or assign(chosen[turn], seen):
                chosen[turn] = text
                return True
        return False

    for item, turn in rows:
        text = normalize(" ".join(item.content.split()))
        when = (
            item.occurred_at if item.kind in {"event", "experience", "plan"} else None
        )
        by_text.setdefault((text, when), {}).setdefault(turn, item)
    for text in by_text:
        if assign(text, set()) and len(chosen) == limit:
            break
    items = (by_text[text][turn] for turn, text in chosen.items())
    return tuple(sorted(items, key=lambda m: m.rowid, reverse=True))
