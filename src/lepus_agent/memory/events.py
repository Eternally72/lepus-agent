"""Event identity outlives the window for implicit edits. Evidence controls that window."""

import json
import re
from dataclasses import replace

from lepus_agent.learning.sources import UserSource
from lepus_agent.shared.lexical import normalize

from .claims import sentences
from .conflict import Decision
from .identifiers import asset_numbers
from .provenance import unverified_automatic
from .taxonomy import mentions
from .temporal import event_range, quoted_day

DRAFT_WINDOW = 72 * 3600
TERMINAL = {"completed", "cancelled", "failed"}
FIELDS = ("start", "end", "location", "actor", "reason", "goal", "process", "result")
_FINAL = {
    "completed": r"完成了|已(?:经)?完成|已(?:经)?结束|成功了|修好了|\b(?:completed|finished|succeeded)\b",
    "cancelled": r"已(?:经)?取消|取消了|\bcancell?ed\b",
    "failed": r"失败了|已失败|\bfailed\b",
}
_OUTCOME = re.compile("|".join(_FINAL.values()), re.IGNORECASE)
_STEP = re.compile(
    r"完成了?([\u3400-\u9fff]{2,})|\b(?:completed|finished) (?:the|a|an) ([\w -]+)",
    re.IGNORECASE,
)
_UNCONFIRMED = re.compile(
    r"未|没|不|如果|可能|假如|[?？]|\b(if|not|might|never)\b",
    re.IGNORECASE,
)


def _occurrence(kind, sources, details):
    days = {
        day
        for t in sources
        if (day := quoted_day(t.quote, t.source.text, kind, t.stated_at)) is not None
    }
    if kind in {"event", "experience", "plan"}:
        periods = {
            (start, end): labels
            for t in sources
            if (period := event_range(t.quote, t.stated_at))
            for labels, start, end in [period]
        }
        if len(periods) == 1:
            (start, stop), labels = next(iter(periods.items()))
            if all(start <= day <= stop for day in days):
                details["start"], details["end"] = labels
                return start
        if periods:
            return None
    return next(iter(days)) if len(days) == 1 else None


def _fields(row, sources):
    details = {}
    for key in FIELDS:
        value = row.get(key)
        if key == "process" and isinstance(value, str) and len(value) <= 180:
            # A compact progress list may contain several independently quoted steps.
            parts = [x.strip() for x in re.split(r"[；;]", value) if x.strip()]
            if len(parts) > 1 and all(
                any(x in t.quote for t in sources) for x in parts
            ):
                details[key] = " · ".join(parts)
                continue
        if (
            isinstance(value, str)
            and 0 < len(value.strip()) <= 180
            and any(value in t.quote for t in sources)
        ):
            details[key] = value
    return details


def completed_step(text: str, subject: str) -> str:
    """In 'the exhibition completed the setup', only the setup is complete."""
    if not subject:
        return ""
    for line in reversed(sentences(text)):
        match = _STEP.search(line)
        if (
            match
            and not _OUTCOME.search(line, match.end())
            and normalize(subject) in normalize(line[: match.start()])
            and normalize(subject) not in normalize(match[0])
        ):
            return match[0].strip()
        if _OUTCOME.search(line):
            break
    return ""


def extract(row, sources):
    """A status and its date must describe the same event as the cited outcome."""
    if not sources:
        return "unknown", {}, None
    details = _fields(row, sources)
    state = row.get("state")
    subject = row.get("subject")
    # Status can precede a housekeeping note in the same turn or in a batch.
    update = next(
        (
            t
            for t in reversed(sources)
            if t.prior is None and (_OUTCOME.search(t.quote) or _STEP.search(t.quote))
        ),
        None,
    )
    if (
        update
        and isinstance(subject, str)
        and row["kind"] in ("event", "experience", "plan")
        and (step := completed_step(update.quote, subject))
    ):
        details.pop("end", None)
        details.pop("result", None)
        if (
            state == "planned"
            or update.role == "plan"
            or _UNCONFIRMED.search(update.quote)
            or re.search(
                r"计划|打算|预计|\bplan(?:s|ned)?\b", update.quote, re.IGNORECASE
            )
        ):
            details.pop("process", None)
            return "unknown", details, None
        if len(step) <= 180:
            details["process"] = step
        return "ongoing", details, None
    if state in ("planned", "ongoing"):
        return state, details, _occurrence(row["kind"], sources, details)
    if (
        update
        and update.role not in ("hypothesis", "plan")
        and isinstance(state, str)
        and state in _FINAL
        and (not isinstance(subject, str) or not subject or subject in update.quote)
        and re.search(_FINAL[state], update.quote, re.IGNORECASE)
        and not _UNCONFIRMED.search(update.quote)
    ):
        return state, details, _occurrence(row["kind"], sources, details)
    return (
        "planned" if row["kind"] == "plan" else "unknown",
        details,
        _occurrence(row["kind"], sources, details),
    )


def draft_open(kind, state, last, at):
    return (
        kind in {"event", "experience", "plan"}
        and state not in TERMINAL
        and 0 <= at - last < DRAFT_WINDOW
    )


_REPEAT = re.compile(
    r"另一次|新一轮|下(?:一)?次|第二次|另一场|又一场|重新举行|再次举办|\b(?:another|next)\b",
    re.IGNORECASE,
)


def _subject(text, project):
    """Match the complete activity name following a named project, not a prefix."""
    match = re.search(
        re.escape(project)
        + r"(?:项目)?的?([\w·]{2,22}?)(?=设在|正在|已经|仍在|已结束|[，。,:：])",
        text,
    )
    return match[1] if match else ""


def suggested_prior(store, turns, draft):
    """Only bridge a missing optional link for a unique, explicitly resumed event."""
    if (
        draft.operation in ("create", "correct")
        or draft.continues
        or draft.restored
        or draft.kind not in {"plan", "event", "experience"}
        or any(t.prior for t in draft.turns)
    ):
        return draft
    projects = [name for kind, name in draft.entities if kind == "project"]
    if len(projects) != 1:
        return draft
    project = projects[0]
    subjects = set()
    for turn in draft.turns:
        text = normalize(turn.quote)
        if _REPEAT.search(text):
            return draft
        if (
            turn.role != "hypothesis"
            and (
                "继续" in text
                or draft.state in TERMINAL
                or draft.operation in ("append", "update")
            )
            and (item := _subject(text, project))
        ):
            subjects.add(item)
    if len(subjects) != 1:
        return draft
    subject = subjects.pop()
    if draft.subject and subject not in draft.subject:
        return draft
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT v.id,v.content FROM memory_versions v JOIN memories m ON m.id=v.memory_id
        JOIN memory_cards c ON c.version_id=v.id JOIN memory_entities e ON e.version_id=v.id
        JOIN memory_auto_saves a ON a.version_id=v.id
        WHERE {where} AND m.workspace=? AND c.session_id=? AND e.kind='project' AND e.name=?
        AND c.state IN ('ongoing','planned') AND v.closed_by IS NULL LIMIT 17""",
        (*params, store.workspace, draft.turns[-1].source.session_id, project),
    ).fetchall()
    if len(rows) > 16:
        return draft
    matches = [
        v
        for v, body in rows
        if any(
            _subject(normalize(line), project) == subject for line in body.splitlines()
        )
    ]
    if len(matches) == 1:
        for t in turns:
            if t.prior == matches[0]:
                return replace(
                    draft, turns=(t, *draft.turns), continues=t.prior, subject=subject
                )
    return draft


def continuation(store, draft):
    """A model reference only selects a candidate. Require shared, scoped evidence."""
    if not draft.continues or draft.decision.targets or draft.blocked or draft.restored:
        return draft
    last = draft.turns[-1]
    prior = draft.continues
    from .store import COLUMNS, TABLES

    row = store.db.execute(
        f"""SELECT {COLUMNS},c.details,c.state, (SELECT max(stated_at) FROM memory_spans WHERE version_id=v.id)
        FROM {TABLES} JOIN memory_cards c ON c.version_id=v.id JOIN memory_auto_saves a ON a.version_id=v.id
        WHERE v.id=? AND c.session_id=? AND m.workspace=?""",
        (prior, last.source.session_id, store.workspace),
    ).fetchone()
    if not row:
        return draft
    old = store.memory(row[:-3])
    if (
        old.kind not in ("event", "experience", "plan")
        or draft.kind not in ("event", "experience", "plan")
        or row[-1] is None
    ):
        return draft
    fresh = [t for t in draft.turns if t.prior is None and t.role != "hypothesis"]
    if not fresh or any(_REPEAT.search(t.quote) for t in fresh):
        return draft
    if old.occurred_at is not None and any(
        (t is last or not draft.subject or draft.subject in normalize(t.quote))
        and not completed_step(t.quote, draft.subject)
        and (day := quoted_day(t.quote, t.source.text, draft.kind, t.stated_at))
        is not None
        and old.occurred_at != day
        for t in fresh
    ):
        return draft
    if old.valid_from >= last.stated_at or row[-2] in TERMINAL:
        return draft
    retained = store.db.execute(
        "SELECT kind,name FROM memory_entities WHERE version_id=? ORDER BY kind,name",
        (prior,),
    ).fetchall()
    shared = set(draft.entities).intersection(retained)
    statements = [
        normalize(t.quote)
        for t in draft.turns
        if t.prior is None and t.role != "hypothesis"
    ]
    names = [
        name
        for kind, name in shared
        if kind in ("project", "work", "organization", "place")
        and any(mentions(s, name) for s in statements)
    ]
    if not names or not any(
        t.prior == prior and t.quote in old.content for t in draft.turns
    ):
        return draft
    # A shared project alone cannot connect different activities. Discard
    # name prefixes from a quoted subject before checking both statements.
    subject = draft.subject
    for name in sorted(names, key=len, reverse=True):
        if subject.startswith(name):
            subject = subject.removeprefix(name)
            # Project entities drop their type marker, quoted subjects keep it.
            if ("project", name) in shared:
                subject = subject.removeprefix("项目")
            break
    subject = subject.removeprefix("的").removeprefix("这次").removeprefix("本次")
    if subject and (
        subject not in normalize(old.content)
        or not any(
            subject in text and any(n in text for n in names) for text in statements
        )
    ):
        return draft
    if len(subject) < 2 and (
        not any(n in normalize(last.quote) for n in names)
        or not draft_open(old.kind, row[-2], row[-1], last.stated_at)
        or not any(kind == "project" and name in names for kind, name in shared)
    ):
        return draft

    # Distinct device numbers disambiguate repeated repairs on a shared project.
    old_codes = asset_numbers(old.content)
    new_codes = asset_numbers(" ".join(statements))
    if old_codes and new_codes and old_codes.isdisjoint(new_codes):
        return draft
    previous = json.loads(row[-3])
    if any(
        previous.get(k) and draft.details.get(k, previous[k]) != previous[k]
        for k in ("actor", "start")
    ):
        return draft
    # The prompt carries a small window. Rebuild the complete chain locally.
    if unverified_automatic(store, (old,)):
        return replace(draft, blocked=True)
    history = []
    for key, start, stop, stamp, role in store.db.execute(
        """SELECT turn_id,start,stop,stated_at,role FROM memory_spans
        WHERE version_id=? ORDER BY stated_at,rowid""",
        (prior,),
    ):
        source = UserSource.load(
            store.db, store.workspace, key, session_id=last.source.session_id
        )
        if not source:
            return replace(draft, blocked=True)
        history.append(
            replace(
                last,
                source=source,
                stated_at=stamp,
                prior=prior,
                role=role,
                answer="",
                excerpt=source.text[start:stop],
                segment=(start, stop),
            )
        )
    # A continuation inherits the live index, not the model's retelling of old
    # turns. In particular a detached name needs a fresh mention to reappear.
    added = [
        (kind, name)
        for kind, name in draft.entities
        if (kind, name) not in retained and any(mentions(s, name) for s in statements)
    ]
    return replace(
        draft,
        decision=Decision("update", (old,)),
        effective_at=last.stated_at,
        turns=(*history, *(t for t in draft.turns if t.prior is None)),
        entities=(*retained, *added),
        details=previous | draft.details,
        occurred_at=draft.occurred_at or old.occurred_at,
        state=row[-2] if draft.state == "unknown" else draft.state,
    )


def independent_event(draft):
    """Discard carried context when a proposed continuation fails local checks."""
    new = tuple(t for t in draft.turns if t.prior is None)
    last = new[-1]
    body = "\n".join(t.quote for t in new)
    return replace(
        draft,
        turns=new,
        continues=None,
        summary=body[:1800],
        title=last.quote[:70].replace("\n", " "),
        entities=tuple((k, n) for k, n in draft.entities if n in normalize(body)),
        details={
            k: v for k, v in draft.details.items() if v in body or k == "execution"
        },
        occurred_at=quoted_day(
            last.quote, last.source.text, draft.kind, last.stated_at
        ),
    )
