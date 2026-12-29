"""Bind user changes to original evidence. A model never selects a target."""

import json
import re
from dataclasses import replace

from lepus_agent.learning.sources import UserSource
from lepus_agent.shared.lexical import normalize

from .cards import Draft, Turn, alignment
from .choices import retraction, stated_choice
from .conflict import Decision
from .events import completed_step, continuation, independent_event, suggested_prior
from .provenance import approved_spans, bound_relation, unverified_automatic
from .store import COLUMNS, TABLES, AtomicStore, Memory


def matches_value(value: str, text: str) -> bool:
    return bool(
        re.search(
            r"(?<![a-z0-9_])" + re.escape(normalize(value)) + r"(?![a-z0-9_])",
            normalize(text),
        )
    )


def _targets(
    store: AtomicStore, entity: tuple[str, str], value: str, kinds: tuple[str, ...]
) -> tuple[Memory, ...]:
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES}
        JOIN memory_entities e ON e.version_id=v.id
        WHERE {where} AND m.workspace=? AND e.kind=? AND e.name=?
        AND v.version=m.version AND v.declared=0 AND v.closed_by IS NULL
        ORDER BY v.id DESC LIMIT 65""",
        (*params, store.workspace, *entity),
    ).fetchall()
    if len(rows) > 64:
        return ()
    candidates = tuple(
        store.memory(r) for r in rows if r[5] in kinds and matches_value(value, r[4])
    )
    # A grouped plan can mention two projects with different activities.
    # A subject and entity from separate statements cannot retire the whole card.
    supported = {
        s.memory_id
        for span in approved_spans(store, candidates)
        for s in span.statements()
        if entity in s.entities and matches_value(value, s.quote)
    }
    return tuple(item for item in candidates if item.id in supported)


def _correction(store: AtomicStore, t: Turn) -> Draft | None:
    text = t.source.text
    if t.prior is not None or len(text) > 1800 or not (pair := retraction(text)):
        return None
    project, value = pair
    for name in (project, project + "项目"):
        found = _targets(
            store, ("project", name), value, ("preference", "decision", "fact")
        )
        if found:
            return Draft(
                f"{project} · {value} 选用原因更正",
                text,
                "constraint",
                (t,),
                (("project", name),),
                "",
                None,
                decision=Decision("correct", found),
            )
    return Draft(
        f"{project} · {value} 选用原因更正",
        text,
        "constraint",
        (t,),
        (("project", project),),
        "",
        None,
        decision=Decision("correct"),
        seek=project,
    )


def _property_change(store: AtomicStore, draft: Draft) -> Draft:
    """Only a complete, typed assignment may retire an entire automatic card."""
    if draft.kind != "fact" or len(draft.turns) != 1 or draft.restored:
        return draft
    turn = draft.turns[0]
    if turn.prior or turn.quote != turn.source.text or turn.segment:
        return draft
    change = bound_relation(turn.quote, turn.role, draft.entities)
    if not change or change.action == "add":
        return draft
    subject, attribute, value = map(normalize, change.triple)
    targets = _targets(store, change.subject, attribute, ("fact",))
    if len(targets) != 1:
        return draft
    (old,) = targets
    spans = approved_spans(store, targets)
    if (
        len(spans) != 1
        or not (prior := spans[0].relation)
        or spans[0].quote != old.content
        or spans[0].stated_at >= turn.stated_at
        or (normalize(prior[0]), normalize(prior[1])) != (subject, attribute)
        or normalize(prior[2]) == value
        or (change.value_kind, normalize(prior[2])) not in spans[0].entities
        or store.db.execute(
            "SELECT 1 FROM memory_card_inputs WHERE parent=? OR child=?",
            (old.rowid, old.rowid),
        ).fetchone()
        or not store.db.execute(
            "SELECT 1 FROM memory_auto_saves WHERE version_id=?", (old.rowid,)
        ).fetchone()
        or unverified_automatic(store, targets)
    ):
        return draft
    return replace(
        draft,
        decision=Decision(change.action, targets),
        operation="property",
        effective_at=turn.stated_at if change.action == "update" else None,
    )


_UPDATE = re.compile(
    r"取消|改期|改到|延期|推迟|改为|调整[到为至]|已(?:经)?完成|已结束|已办完|已关闭|\b(?:cancelled|canceled|postponed|rescheduled|completed)\b",
    re.IGNORECASE,
)
_CORRECT = re.compile(
    r"更正|纠正|说错|改口|记错|\b(?:correction|mistaken)\b", re.IGNORECASE
)
_UNSURE = re.compile(
    r"如果|假如|要是|可能|并未|(?:未|没(?:有)?|不)(?:被|曾|再)?(?:取消|改期|延期|改到|完成|结束|关闭|推迟|调整|改为)|[？?]|\b(?:if|might|not|never)\b",
    re.IGNORECASE,
)
_OCCASION = re.compile(
    r"演示|会议|预约|旅行|出差|面试|聚会|航班|发布会|展览|活动|培训|比赛|\b(?:meeting|demo|flight|appointment|interview)\b",
    re.IGNORECASE,
)


def _status(store: AtomicStore, draft: Draft) -> Draft:
    last = draft.turns[-1]
    text = last.quote
    if _UNSURE.search(text):
        return draft
    if _CORRECT.search(text):
        action = "correct"
    elif _UPDATE.search(text) and _UPDATE.search(draft.summary):
        action = "update"
    else:
        return draft
    subject = draft.subject
    if not subject and (match := _OCCASION.search(text)):
        subject = normalize(match[0])
    if (
        not subject
        or subject not in normalize(draft.summary)
        or (action == "update" and completed_step(text, subject))
    ):
        return draft
    kinds = (
        ("plan",)
        if action == "update"
        else ("plan", "fact", "event", "constraint", "decision", "preference")
    )
    matches = {}
    for entity in draft.entities:
        if entity[0] not in {"project", "work", "organization", "person"}:
            continue
        for item in _targets(store, entity, subject, kinds):
            if item.valid_from < last.stated_at:
                matches[item.id] = item
    if not matches or len(matches) > 8:
        return draft
    return replace(
        draft,
        decision=Decision(action, tuple(matches.values())),
        subject=subject,
        effective_at=last.stated_at if action == "update" else None,
    )


def _split_choice(draft: Draft, covered: set[UserSource]) -> Draft | None:
    """Rescue a separate choice only from its own complete, unambiguous turn."""
    if len(draft.turns) != 2:
        return None
    turn, correction = draft.turns
    if turn.prior is not None or turn.source in covered:
        return None
    pair = retraction(correction.source.text)
    choice = stated_choice(turn.source.text)
    if (
        not pair
        or not choice
        or choice.entity != pair[0]
        or matches_value(pair[1], turn.source.text)
    ):
        return None
    return Draft(
        "独立选择 · " + choice.attribute,
        turn.source.text,
        "preference",
        (replace(turn, excerpt=""),),
        (("project", choice.entity),),
        "",
        None,
        split=True,
    )


def changes(store: AtomicStore, turns: list[Turn], drafts: list[Draft]) -> list[Draft]:
    # A teaching turn can supply two independent excerpts with the same
    # turn_id. A retraction only replaces its own source interval.
    independent = {t.source: c for t in turns if (c := _correction(store, t))}
    covered = {
        t.source
        for d in drafts
        if not any(t.source in independent for t in d.turns)
        for t in d.turns
    }
    result = list(independent.values())
    for draft in drafts:
        if any(t.source in independent for t in draft.turns):
            # Never turn a mixed summary into a second, unversioned replacement.
            if len(draft.turns) > 1:
                result.append(
                    _split_choice(draft, covered) or replace(draft, blocked=True)
                )
            continue
        draft = suggested_prior(store, turns, draft)
        planned = continuation(store, draft)
        if not planned.decision.targets and draft.entities:
            planned = _property_change(store, planned)
        if not planned.decision.targets:
            planned = (
                independent_event(planned)
                if planned.continues
                else planned
                if draft.operation == "create"
                else _status(store, planned)
            )
        if not planned.decision.targets and draft.entities:
            planned = replace(planned, alignment=alignment(store, draft.entities))
        result.append(planned)
    return result


def resolve(store: AtomicStore, binding: dict) -> tuple[Decision, bool]:
    items = []
    for key, version in binding.get("targets", ()):
        try:
            old = store.get(key)
        except ValueError:
            return Decision(), True
        if (
            old.version != version
            or old.version != old.latest
            or old.workspace != store.workspace
            or old.closed_by
            or old.declared
        ):
            return Decision(), True
        items.append(old)
    decision = Decision(binding.get("action", "add"), tuple(items))
    if decision.action == "correct" and decision.targets:
        # Withdrawing a parent invalidates its descendants. A replacement
        # cannot use any of those same versions as its evidence.
        prior = [r["prior"] for r in binding["episode"]["sources"] if r.get("prior")]
        if (
            prior
            and store.db.execute(
                """WITH RECURSIVE inputs(id) AS (
                SELECT value FROM json_each(?)
                UNION SELECT parent FROM memory_card_inputs i JOIN inputs ON i.child=inputs.id
            ) SELECT 1 FROM inputs WHERE id IN (SELECT value FROM json_each(?)) LIMIT 1""",
                (json.dumps(prior), json.dumps([item.rowid for item in items])),
            ).fetchone()
        ):
            return decision, True
    return decision, False


def replacement_target(
    decision: Decision, action: str | None, key: str | None, version: int | None
) -> Memory | None:
    if not decision.targets:
        if (
            action not in (None, "add")
            or key is not None
            or version is not None
            or decision.action != "add"
        ):
            raise ValueError("会话情境不能覆盖其他记忆")
        return None
    if (
        action != decision.action
        or type(version) is not int
        or (key, version) not in decision.versions
    ):
        raise ValueError("请确认建议的变更方式、目标记忆及版本")
    return next(item for item in decision.targets if item.id == key)


def retire(store: AtomicStore, old: Memory, new: Memory, action: str) -> None:
    """Close the previous version in the transaction publishing its replacement."""
    if action == "correct":
        store.db.execute(
            "UPDATE memory_versions SET closed_by='corrected' WHERE id=?", (old.rowid,)
        )
    else:
        if new.valid_from <= old.valid_from:
            raise ValueError("更新必须晚于旧版本的生效时间")
        store.db.execute(
            "UPDATE memory_versions SET closed_by='superseded',valid_until=? WHERE id=?",
            (new.valid_from, old.rowid),
        )
    store.db.execute(
        "INSERT INTO memory_changes VALUES (?,?,?)", (old.rowid, new.rowid, action)
    )
