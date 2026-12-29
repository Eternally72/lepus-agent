"""Narrow automatic evidence selection without changing stored facts or search."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize, terms
from lepus_agent.shared.references import MemoryReference

from .claims import Claim, assignment, identify, tentative_quote
from .identifiers import IDENTIFIER, record_text, single_identifier
from .provenance import approved_spans
from .query import is_relational
from .store import COLUMNS, TABLES, AtomicStore, Memory, View

# Keep the gate small: a single named property of a single numbered subject.
_PROPERTY = re.compile(r"\s*的\s*([\w-]{2,32})")
_MULTIPLE = re.compile(
    r"和|或者?|以及|分别|对比|比较|区别|[、/]|所有|全部|相关信息|详情|概况"
)
_PROVISIONAL = re.compile(r"临时|暂时|暂定|暂用|候补|替补")
_PREFACE = re.compile(
    r"^(?:请|麻烦)?(?:帮我)?(?:记住|记下|记录|登记)(?:来|一下)?\s*[,：:]\s*"
)
_DETAIL = re.compile(
    r"\b(?:[A-Z][a-z]+(?:[A-Z][a-z]+)*|[a-z][A-Z][a-z]+|(?:19|20)\d{2})\b"
)
_NAMED = re.compile(
    r"(?:请问|帮我确认一下|请告诉我|我想知道)?\s*(?P<subject>[\w-]{2,40}?)"
    r"(?:目前|当前|现在)?\s*的\s*(?P<field>[\w-]{2,24}?)"
    r"(?:确定|大约)?(?:是|为|在|叫)?(?:什么|哪里|哪儿|谁|哪一天|哪天|几号|多少[钱人]?|几[点元])?\?$"
)
_FIELDS = (
    ("地址", "地点", "位置", "场地", "会场", "场所"),
    ("负责人", "项目负责人", "主责人", "责任人"),
    ("负责小组", "负责团队", "负责部门", "主管部门"),
    ("费用", "花费", "开销", "支出"),
    ("预算", "预算金额", "经费预算"),
    ("电话", "电话号码", "联系电话", "联系号码"),
    ("邮箱", "邮件地址", "电子邮箱"),
)
_EQUIVALENTS = {entry: family for family in _FIELDS for entry in family}
_WHEN = ("时间", "日期", "日子")
_ROSTER = re.compile(r"(?:排班|值班|轮班|当班|值守|轮值)(?:表|日|日期|时间|日程|安排)?")
_TEAM = re.compile(r"(?:团队|小组|部门|班组|单位)$")
_DESTINATION = re.compile(
    r"(?:请问)?(?P<anchor>[\u3400-\u9fff]{1,10}?(?:本|下|上|这)?(?:周|星期)[一二三四五六日天])"
    r"(?:要|准备|打算|会|将)?去(?:哪里|哪儿?|什么地方)\??"
)
_TRIP = re.compile(r"(?:要|准备|打算|会|将)?(去|前往|参加|出席|参与)([\w-]{2,40})")


def _fields(field: str) -> tuple[str, ...]:
    if _ROSTER.fullmatch(field):
        return (field, "排班")
    if field.endswith(_WHEN):
        return tuple(field[:-2] + suffix for suffix in _WHEN)
    name = re.sub(r"(?<=人)(?:个人)?姓名$", "", field)
    return _EQUIVALENTS.get(name, (field,))


def _single_claim(item: Memory) -> Claim | None:
    # Do not infer anything about a paragraph from its first clause.
    text = _PREFACE.sub("", normalize(item.content)).rstrip("。.!！")
    if re.search(r"[。.!！;；\n]", text) or "," in text.partition("的")[2]:
        return None
    return identify(text)


@dataclass(frozen=True)
class NamedLookup:
    subject: str
    fields: tuple[str, ...]
    bridges: tuple[Memory, ...] = ()
    target: Memory | None = None
    next_fields: tuple[str, ...] = ()
    missing_link: tuple[str, ...] = ()

    @classmethod
    def resolve(cls, query: str, records: Iterable[Memory]) -> NamedLookup | None:
        line = query.rpartition("\n")[2]
        if (
            line.count("的") not in (1, 2, 3)
            or _MULTIPLE.search(line)
            or IDENTIFIER.search(line)
        ):
            return None
        match = _NAMED.fullmatch(line)
        if not match or is_relational(line):
            return None
        subject, field = match.groups()
        *via, field = field.split("的")
        if not field or not all(via):
            return None
        fields = _fields(via[1] if len(via) == 2 else field)
        links = []
        anchored = False
        has_terminal = False
        for item in records:
            if (
                len(via) == 1
                and not has_terminal
                and (terminal := assignment(normalize(item.content)))
                and terminal.entity not in line
                and terminal.attribute in fields
            ):
                has_terminal = True
            claim = _single_claim(item)
            if not claim or claim.entity != subject:
                continue
            anchored = True
            if not via and not set(fields).isdisjoint(_fields(claim.attribute)):
                return cls(subject, fields)
            if (via and claim.attribute in _fields(via[0])) or (
                not via and "排班" in fields and _TEAM.search(claim.attribute)
            ):
                links.append((item, claim.value))
        if len(links) == 1:
            bridge, name = links[0]
            if re.fullmatch(r"[\w-]{2,40}", name) and not tentative_quote(
                bridge.content, bridge.content
            ):
                return cls(
                    name,
                    fields,
                    (bridge,),
                    next_fields=_fields(field) if len(via) == 2 else (),
                )
        if len(via) == 2:
            # A missing or ambiguous first link cannot justify a later value.
            return cls(subject, fields, next_fields=_fields(field))
        if has_terminal:
            # A statement naming both the owner and role may still be
            # embedded in a longer quote. A terminal property alone cannot
            # identify whose office, phone or other value the user asked for.
            return cls(subject, fields, missing_link=_fields(via[0]))
        return (
            cls(subject, fields) if anchored and not via and len(fields) > 1 else None
        )

    def matches_origin(self, text: str) -> bool:
        if not self.missing_link:
            return True
        text = normalize(text)
        return self.subject in text and any(term in text for term in self.missing_link)

    def exclusion(self, item: Memory) -> str | None:
        if self.missing_link:
            return None if self.matches_origin(item.content) else "invalid_path"
        if self.next_fields and not self.bridges:
            return "invalid_path"
        if self.bridges:
            if item in self.bridges:
                return None
            if item.workspace != self.bridges[0].workspace:
                return "scope_mismatch"
        claim = _single_claim(item)
        if not claim:
            return None
        if claim.entity != self.subject and (
            self.bridges or self.subject not in item.aliases
        ):
            return "entity_mismatch"
        if set(self.fields).isdisjoint((*_fields(claim.attribute), *item.aliases)):
            return "attribute_mismatch"
        return None

    def advance(self, item: Memory) -> NamedLookup | None:
        claim = _single_claim(item)
        if not claim or not re.fullmatch(r"[\w-]{2,40}", claim.value):
            return None
        if claim.value == self.subject:
            return None
        return NamedLookup(claim.value, self.next_fields, (*self.bridges, item))

    def linked_fact(self, store: AtomicStore, view: View, limit: int) -> Memory | None:
        """One bounded phrase lookup. A shared value alone cannot establish a link."""
        if not self.bridges:
            return None
        where, params = view.predicate()
        phrase = 'terms : "' + " ".join(terms(self.subject + "的")) + '"'
        rows = store.db.execute(
            f"""SELECT {COLUMNS} FROM {TABLES} JOIN memory_fts ON memory_fts.rowid=v.id
                WHERE {where} AND m.workspace=? AND memory_fts MATCH ?
                LIMIT ?""",
            (*params, self.bridges[0].workspace, phrase, limit + 1),
        ).fetchall()
        if len(rows) > limit:
            return None
        target = None
        for row in rows:
            item = store.memory(row)
            claim = _single_claim(item)
            if not claim or claim.entity != self.subject or self.exclusion(item):
                continue
            if (
                target
                or item in self.bridges
                or tentative_quote(item.content, item.content)
            ):
                return None
            target = item
        return target


def destination(
    query: str, records: Iterable[Memory]
) -> tuple[list[Memory], NamedLookup | None] | None:
    """Keep an explicit weekday verbatim. Never guess which week was meant."""
    match = _DESTINATION.fullmatch(query)
    if not match or _MULTIPLE.search(match["anchor"]):
        return None
    anchor = match["anchor"]
    trips = []
    for item in records:
        text = _PREFACE.sub("", normalize(item.content)).rstrip("。.!！")
        if not text.startswith(anchor):
            continue
        action = text[len(anchor) :]
        if not re.search(r"去|前往|参加|出席|参与|取消|改期|在|到|地点|安排", action):
            continue
        trips.append((item, _TRIP.fullmatch(action)))
    # Preserve conflicting statements in their own words. A single definite
    # attendance statement is required before looking up a venue.
    if len(trips) == 1:
        item, action = trips[0]
        if (
            action
            and action[1] in ("参加", "出席", "参与")
            and not _MULTIPLE.search(action[2])
            and not tentative_quote(item.content, item.content)
        ):
            return [item], NamedLookup(action[2], _fields("地点"), (item,))
    return [item for item, _ in trips], None


@dataclass(frozen=True)
class PropertyLookup:
    identifier: str
    field: str

    @classmethod
    def from_query(cls, query: str) -> PropertyLookup | None:
        code = single_identifier(query)
        if not code or is_relational(query):
            return None
        # Formatting instructions on an earlier line may themselves contain
        # conjunctions. Only restrict a direct request on the final line.
        line = query.rpartition("\n")[2]
        anchor = IDENTIFIER.search(line)
        if not anchor or _MULTIPLE.search(line):
            return None
        match = _PROPERTY.match(line, anchor.end())
        if not match or not re.search(
            r"[?？]|确认|查|回想|告诉|填表|提醒|记得|翻下", line
        ):
            return None
        return cls(code, match[1])

    def exclusion(self, item: Memory) -> str | None:
        claim = _single_claim(item)
        if not claim or not (subject := single_identifier(claim.entity)):
            return None
        if subject != self.identifier:
            if (
                self.identifier not in IDENTIFIER.findall(normalize(item.content))
                and self.identifier not in item.aliases
            ):
                return "identifier_mismatch"
            return None
        if _PROVISIONAL.search(self.field) or any(
            alias in self.field for alias in item.aliases
        ):
            return None
        # An unrelated temporary assignment does not establish a regular
        # property. Keep synonyms and the ordinary unqualified form retrievable.
        if _PROVISIONAL.search(claim.attribute) and set(
            terms(claim.attribute)
        ).isdisjoint(terms(self.field)):
            return "attribute_mismatch"
        return None


def requested_details(prompt: str) -> frozenset[str]:
    """Case-sensitive cues for a soft warning, never grounds for suppression."""
    if "?" not in prompt and "？" not in prompt:
        return frozenset()
    details = set()
    for match in _DETAIL.finditer(prompt):
        # Initial capitals in a sentence are a poor cue for a name.
        prefix = prompt[: match.start()].rstrip()
        if match[0].isdigit() or (prefix and prefix[-1] not in ".!?。！？:："):
            details.add(normalize(match[0]))
    return frozenset(details)


def detail_warning(
    details: frozenset[str], refs: list[MemoryReference], *, searched: bool
) -> MemoryReference | None:
    """Recompute over the current selection. Do not echo prompt terms into system text."""
    if not details or not (searched or any(ref.sources for ref in refs)):
        return None
    missing = set(details)
    for ref in refs:
        missing.difference_update(terms(ref.content))
        if not missing:
            return None
    return MemoryReference(
        "所选记忆未逐字覆盖问题中的专名或年份。不要把拼写相似的人名、地点或不同时间的记录当作答案。"
        "只有能确认同一对象和条件时才能引用，否则说明依据不足。"
        + ("不要自行认定昵称或别名，缺少对应关系时向用户确认。" if searched else ""),
        "fixed",
        key="unmatched_detail",
    )


@dataclass(frozen=True)
class DetailRequest:
    """A request for a verbatim statement or a single missing named field."""

    subject: str
    fields: tuple[str, ...] = ()

    @classmethod
    def parse(cls, query: str) -> DetailRequest | None:
        if _MULTIPLE.search(query) or IDENTIFIER.search(query):
            return None
        if quote := re.fullmatch(
            r"(?:请问|关于)?([\w.-]{2,40}?)(?:当时)?(?:的)?(?:原话|原文)(?:是?什么)?\??",
            query,
        ):
            return cls(quote[1])
        # Scope only questions asking for the value of a named field. A
        # question inside the subject ("选了什么样的木屋") is free text.
        subject, _, field = query.partition("的")
        if (
            "的" in field
            or not re.search(r"什么|哪里|哪儿|谁|多少|几号|哪天", field)
            or re.match(
                r"我(?:个人|通常|平时|最|更)*(?:偏好|喜欢|习惯|常用|首选)$", subject
            )
            or ("在" in subject and "是什么" in field)
        ):
            return None
        match = _NAMED.fullmatch(query)
        if not match:
            return None
        return cls(match["subject"], _fields(match["field"]))

    def matches_action(self, memory: Memory) -> bool:
        """Allow small wording changes inside the action, not a different subject."""
        text = record_text(memory)
        if self.subject in text:
            return True
        # Require both ends and at least two thirds of the subject's terms.
        # Ignore the question's relation cue when measuring that overlap.
        words = terms(self.subject)
        present = set(terms(text))
        return bool(
            words
            and words[0] in present
            and words[-1] in present
            and 3 * sum(word in present for word in words) >= 2 * len(words)
        )

    def supplement(self, store: AtomicStore, items: list[Memory]) -> dict[int, str]:
        """At most one span lookup, only for visible direct hits about this subject."""
        items = [
            m
            for m in items
            if self.subject in normalize(m.content) or self.subject in m.aliases
        ]
        if not items or any(
            f in normalize(m.content) for m in items for f in self.fields
        ):
            return {}
        versions = {(m.id, m.version): m.rowid for m in items}
        quotes = {}
        for span in approved_spans(store, items):
            text = normalize(span.quote)
            if self.subject in text and (
                not self.fields or any(f in text for f in self.fields)
            ):
                quotes[versions[span.memory_id, span.version]] = span.quote
        return quotes
