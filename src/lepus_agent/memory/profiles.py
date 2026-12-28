"""Explicit and evidence-backed preferences, scoped to their active L0 versions."""

import hashlib
import re
from contextlib import nullcontext
from dataclasses import dataclass, replace
from itertools import groupby
from uuid import uuid4

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import new_transaction, write_transaction

from .choices import enduring_change, inference_signal, personal_choice
from .evidence import independent
from .policy import MemoryPolicy
from .profile_hints import verify_choices
from .provenance import unverified_automatic
from .selection import disputed_versions
from .store import (
    COLUMNS,
    TABLES,
    AtomicStore,
    Memory,
    classify,
    written,
)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def claim_digest(signal: str) -> str:
    return _hash(normalize(signal))


@dataclass(frozen=True)
class Profile:
    signal: str
    workspace: str
    status: str
    sources: tuple[Memory, ...]
    conflict: str = ""
    hint: str = ""
    valid_until: float | None = None

    @property
    def valid_from(self) -> float:
        return min(m.valid_from for m in self.sources)

    @property
    def key(self) -> str:
        return self.signal.partition("=")[0]

    @property
    def id(self) -> str:
        versions = " ".join(f"{m.id}/{m.version}" for m in self.sources)
        return _hash(f"{self.workspace}\0{self.signal}\0{self.status}\0{versions}")[:16]

    @property
    def active(self) -> bool:
        return (
            self.status in ("declared", "confirmed", "supported", "updated")
            and not self.conflict
        )

    @property
    def response_style(self) -> bool:
        """Explicit reply preferences also apply to narrow factual answers."""
        return self.status == "declared" and self.key in {
            "回答语言",
            "常用语言",
            "回复语言",
            "语言",
            "答复格式",
            "回答格式",
            "response language",
            "response format",
        }

    def applies(self, query: str, *, personal: bool) -> bool:
        """Project inventories need project facts, even for a familiar field."""
        if self.response_style:
            return True
        key = normalize(self.key)
        if query.strip(" ?？") == key or self.status == "declared" and key in query:
            return True
        if not personal:
            return False
        if key in {"interest", "passion", "hobby", "兴趣", "爱好"} and re.search(
            r"我的?(?:兴趣|爱好)|\bmy (?:interests?|hobbies|passions?)\b", query
        ):
            return True
        return (
            key in query
            or any(m.domain and normalize(m.domain) in query for m in self.sources)
            or bool(
                re.fullmatch(
                    r"(?:我的|我有哪些)(?:长期|个人)*偏好(?:有哪些)?[?？]?|what are my preferences[?]?",
                    query,
                )
            )
        )

    def reference(self, *, show_ids: bool = True) -> str:
        state = {
            "declared": "明确声明",
            "confirmed": "已确认",
            "supported": "多次提及，自动参考",
            "updated": "本人明确改用",
            "inferred": "待核对",
            "rejected": "已拒绝",
        }[self.status]
        scope = "项目" if self.workspace else "全局"
        mark = f" · {self.conflict}" if self.conflict else ""
        heading = f"L2 · {scope} · {state}{mark} · {self.signal}"
        if not show_ids:
            return heading
        versions = " ".join(f"[{m.id} v{m.version}]" for m in self.sources)
        return f"{heading} {versions}"

    def describe(self, *, show_ids: bool = True) -> str:
        evidence = "\n".join(m.content for m in self.sources if not m.declared)
        prefix = f"{self.id} · " if show_ids else ""
        reason = ""
        if self.hint:
            reason = f"\n{self.hint} 有相同选择，请核对是否适合长期使用。"
        elif self.sources and not self.sources[0].signal:
            reason = "\n依据来自不同场景下的选择。"
        return (
            f"{prefix}{self.reference(show_ids=show_ids)}{reason}\n{evidence}".rstrip()
        )


def declare(store: AtomicStore, signal: str, *, shared: bool = False) -> Memory:
    """A host-only declaration is its own evidence, never a promotion of private data."""
    _, signal = classify("", signal)
    if not signal:
        raise ValueError("请提供 键=值 形式的明确声明")
    scope = "" if shared else store.workspace
    operation = uuid4().hex
    with store.mutation("declare", operation) as info, write_transaction(store.db):
        where, params = store.view().predicate()
        previous = store.db.execute(
            f"""SELECT m.id,v.version,v.signal FROM {TABLES} WHERE {where}
            AND m.workspace=? AND v.declared=1 AND substr(v.signal,1,instr(v.signal,'=')-1)=?
            ORDER BY v.id DESC LIMIT 1""",
            (*params, scope, signal.partition("=")[0]),
        ).fetchone()
        if previous and previous[2] != signal:
            item = store.revise(
                previous[0],
                previous[1],
                signal,
                signal=signal,
                declared=True,
                allow_global=shared,
                operation=operation,
            )
            return written(info, item, "revised")
        item = store.record(
            signal,
            kind="preference",
            signal=signal,
            declared=True,
            global_scope=shared,
            operation=operation,
        )
        return written(info, item, "merged" if previous else "created")


def _claims(store: AtomicStore, *, discover: bool) -> list[Profile]:
    where, params = store.view().predicate()
    # Read-only inspection can precede the first upgrade of an older profile.
    saved = "0"
    if store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='memory_auto_saves'"
    ).fetchone():
        saved = "EXISTS(SELECT 1 FROM memory_auto_saves WHERE version_id=v.id)"
    automatic = set()
    history: dict[tuple[str, str], list[tuple[float, int, str]]] = {}
    rows = store.db.execute(
        f"""SELECT {COLUMNS},{saved},coalesce('session:'||c.session_id,s.turn_id) FROM {TABLES}
        JOIN memory_sources s ON s.version_id=v.id
        LEFT JOIN {store.card_sources} c ON c.version_id=v.id
        WHERE {where} AND v.signal!='' ORDER BY v.id DESC,s.turn_id""",
        params,
    )
    declarations: list[Profile] = []
    inferred: dict[tuple[str, str], Profile] = {}
    groups: dict[tuple[str, str], list[tuple[Memory, str]]] = {}
    aliases: dict[tuple[str, str], set[str]] = {}
    for _, versions in groupby(rows, key=lambda row: row[0]):
        first, *rest = versions
        item = store.memory(first[:-2])
        if first[-2]:
            automatic.add(item.rowid)
        if item.declared:
            declarations.append(
                Profile(item.signal, item.workspace, "declared", (item,))
            )
            continue
        signal = inference_signal(item)
        if not signal:
            continue
        if signal != item.signal:
            aliases.setdefault((item.workspace, claim_digest(signal)), set()).add(
                claim_digest(item.signal)
            )
        # A model label must not bypass the distinct-subject choice check.
        if personal_choice(item):
            continue
        if item.rowid in automatic:
            slot = (item.workspace, normalize(signal).partition("=")[0])
            observation = (item.valid_from, item.rowid, normalize(signal))
            history.setdefault(slot, []).append(observation)
        group = groups.setdefault((item.workspace, normalize(signal)), [])
        group.append((item, first[-1]))
        group.extend((item, row[-1]) for row in rest)
    # A confirmation of the replacement does not move the old value's end date.
    ended = {}
    for (scope, _), points in history.items():
        previous = None
        for at, _, value in sorted(points):
            if previous is not None and previous != value:
                ended[scope, previous] = at
            ended.pop((scope, value), None)
            previous = value
    reviews = {
        (scope, claim): (status, a, b)
        for scope, claim, status, a, b in store.db.execute(
            "SELECT workspace,claim,status,first_version,second_version FROM profile_reviews WHERE workspace IN ('',?)",
            (store.workspace,),
        )
    }
    # Respect a denial recorded under a model label before reassessing its wording.
    for key, previous in aliases.items():
        if any(
            reviews.get((key[0], tag), (None,))[0] == "rejected" for tag in previous
        ):
            reviews[key] = ("rejected", None, None)
    for (scope, signal), group in groups.items():
        key = scope, claim_digest(signal)
        status, a, b = reviews.get(key, ("inferred", None, None))
        sources = ()
        if status == "confirmed":
            sources = independent((r for r in group if r[0].rowid in (a, b)), limit=2)
        if len(sources) < 2:
            sources = independent(group, limit=2)
            if status == "confirmed":
                status = "inferred"
        if status == "inferred" and automatic:
            pair = independent((r for r in group if r[0].rowid in automatic), limit=2)
            if len(pair) == 2:
                sources, status = pair, "supported"
            elif pair and any(
                enduring_change(line, signal) for line in pair[0].content.splitlines()
            ):
                sources, status = pair, "updated"
        if len(sources) == 2 or status == "updated":
            conflict = ""
            until = None
            if status in ("supported", "updated"):
                until = ended.get((scope, signal))
                if until is not None:
                    conflict = "近期偏好冲突，暂停参考"
            inferred[key] = Profile(
                inference_signal(sources[0]),
                scope,
                status,
                sources,
                conflict,
                valid_until=until,
            )
    # Previously confirmed choices must survive changes to summary order and
    # limits. Only their exact L0 versions can carry that confirmation.
    pairs = [
        (a, b)
        for key, (status, a, b) in reviews.items()
        if status == "confirmed"
        and (key not in inferred or inferred[key].status != "confirmed")
    ]
    for hint, signal, sources in verify_choices(store, pairs, discover=discover):
        scope = sources[0].workspace
        key = scope, claim_digest(signal)
        status, a, b = reviews.get(key, ("inferred", None, None))
        if status == "confirmed" and {m.rowid for m in sources} != {a, b}:
            status = "inferred"
        if not hint and status != "confirmed":
            continue
        if key not in inferred or (status == "confirmed" and not hint):
            inferred[key] = Profile(signal, scope, status, sources, hint=hint)
    return declarations + list(inferred.values())


def profiles(
    store: AtomicStore, user_text: str = "", *, discover: bool = True
) -> list[Profile]:
    """Discover new patterns only during inspection, never on the chat path."""
    db = store.db
    with nullcontext() if db.in_transaction else new_transaction(db, write=False):
        return resolve_profiles(store, user_text, discover=discover)


def resolve_profiles(
    store: AtomicStore, user_text: str, *, discover: bool = True
) -> list[Profile]:
    """Resolve independent keys using the same read snapshot as the given views."""
    claims = _claims(store, discover=discover)
    invalid = unverified_automatic(store, (m for p in claims for m in p.sources))
    if invalid:
        claims = [
            replace(p, conflict="原话已失效")
            if any(m.rowid in invalid for m in p.sources)
            else p
            for p in claims
        ]
    paused = disputed_versions(store, (m for p in claims for m in p.sources))
    if paused:
        claims = [
            replace(p, conflict="本人选择待纠错")
            if any((m.id, m.version) in paused for m in p.sources)
            else p
            for p in claims
        ]
    handwritten = {
        normalize(m[1])
        for line in user_text.splitlines()
        if (m := re.fullmatch(r"\s*(?:[-*+]\s+)?([^=：:]{1,40})[=：:]\s*\S.*", line))
    }

    def rank(item: Profile) -> tuple[bool, bool, bool]:
        return (
            item.status == "declared",
            item.status == "confirmed",
            bool(item.workspace),
        )

    output = []
    for key, group in groupby(sorted(claims, key=lambda p: p.key), key=lambda p: p.key):
        items = list(group)
        best = max((rank(item) for item in items if item.active), default=None)
        winners = [item for item in items if item.active and rank(item) == best]
        values = {normalize(p.signal) for p in winners}
        for item in items:
            if item.status == "rejected" or item.conflict:
                output.append(item)
                continue
            if key in handwritten or any(
                m.signal.partition("=")[0] in handwritten for m in item.sources
            ):
                item = replace(item, conflict="USER.md 优先")
            elif len(values) > 1:
                item = replace(item, conflict="同级冲突，待核对")
            elif winners and item not in winners:
                reason = (
                    "已有相同偏好"
                    if normalize(item.signal) in values
                    else "与生效偏好冲突"
                )
                item = replace(item, conflict=reason)
            output.append(item)
    return output


def review_profile(
    store: AtomicStore, policy: MemoryPolicy, profile_id: str, *, approve: bool
) -> str:
    if policy.read == "off" or policy.write == "off":
        raise ValueError("审核画像需要开启长期记忆读取和写入")
    with write_transaction(store.db):
        item = next((p for p in profiles(store) if p.id == profile_id), None)
        if (
            not item
            or (approve and item.conflict == "本人选择待纠错")
            or (
                item.status not in ("inferred", "supported")
                and (approve or item.status not in ("confirmed", "updated"))
            )
        ):
            raise ValueError("画像不存在、已处理或证据已变化，请重新查看")
        a, b = item.sources if approve else (None, None)
        store.db.execute(
            """INSERT OR REPLACE INTO profile_reviews
            (workspace,claim,status,first_version,second_version) VALUES(?,?,?,?,?)""",
            (
                item.workspace,
                claim_digest(item.signal),
                "confirmed" if approve else "rejected",
                a.rowid if approve else None,
                b.rowid if approve else None,
            ),
        )
    return (
        "已确认画像，仍按声明和冲突规则生效" if approve else "已拒绝画像，保留来源记忆"
    )


def describe_profiles(items: list[Profile], *, rejected: bool = False) -> str:
    return (
        "\n\n".join(
            item.describe() for item in items if rejected or item.status != "rejected"
        )
        or "暂无结构化画像"
    )
