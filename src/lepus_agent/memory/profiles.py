"""L3 declarations and human-reviewed inferences, scoped to their L0 evidence."""

import hashlib
import re
from dataclasses import dataclass, replace
from itertools import groupby
from uuid import uuid4

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import new_transaction, write_transaction

from .evidence import independent
from .policy import MemoryPolicy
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

    @property
    def key(self) -> str:
        return self.signal.partition("=")[0]

    @property
    def id(self) -> str:
        versions = " ".join(f"{m.id}/{m.version}" for m in self.sources)
        return _hash(f"{self.workspace}\0{self.signal}\0{self.status}\0{versions}")[:16]

    @property
    def active(self) -> bool:
        return self.status in ("declared", "confirmed") and not self.conflict

    def reference(self, *, show_ids: bool = True) -> str:
        state = {
            "declared": "明确声明",
            "confirmed": "已确认",
            "inferred": "待核对",
            "rejected": "已拒绝",
        }[self.status]
        scope = "项目" if self.workspace else "全局"
        mark = f" · {self.conflict}" if self.conflict else ""
        heading = f"L3 · {scope} · {state}{mark} · {self.signal}"
        if not show_ids:
            return heading
        versions = " ".join(f"[{m.id} v{m.version}]" for m in self.sources)
        return f"{heading} {versions}"

    def describe(self, *, show_ids: bool = True) -> str:
        evidence = "\n".join(m.content for m in self.sources if not m.declared)
        prefix = f"{self.id} · " if show_ids else ""
        return f"{prefix}{self.reference(show_ids=show_ids)}\n{evidence}".rstrip()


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


def _claims(store: AtomicStore) -> list[Profile]:
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT {COLUMNS},s.turn_id FROM {TABLES}
        JOIN memory_sources s ON s.version_id=v.id
        WHERE {where} AND v.signal!='' ORDER BY v.id DESC,s.turn_id""",
        params,
    )
    claims: list[Profile] = []
    groups: dict[tuple[str, str], list[tuple[Memory, str]]] = {}
    for _, versions in groupby(rows, key=lambda row: row[0]):
        first, *rest = versions
        item = store.memory(first[:-1])
        if item.declared:
            claims.append(Profile(item.signal, item.workspace, "declared", (item,)))
            continue
        group = groups.setdefault((item.workspace, normalize(item.signal)), [])
        group.append((item, first[-1]))
        group.extend((item, row[-1]) for row in rest)
    reviews = {
        (scope, claim): (status, a, b)
        for scope, claim, status, a, b in store.db.execute(
            "SELECT workspace,claim,status,first_version,second_version FROM profile_reviews WHERE workspace IN ('',?)",
            (store.workspace,),
        )
    }
    for (scope, signal), group in groups.items():
        status, a, b = reviews.get(
            (scope, claim_digest(signal)), ("inferred", None, None)
        )
        sources = ()
        if status == "confirmed":
            sources = independent((r for r in group if r[0].rowid in (a, b)), limit=2)
        if len(sources) < 2:
            sources = independent(group, limit=2)
            if status == "confirmed":
                status = "inferred"
        if len(sources) == 2:
            claims.append(Profile(sources[0].signal, scope, status, sources))
    return claims


def profiles(store: AtomicStore, user_text: str = "") -> list[Profile]:
    """Resolve each key independently. Never guess between equally ranked values."""
    if store.db.in_transaction:
        claims = _claims(store)
    else:
        with new_transaction(store.db, write=False):
            claims = _claims(store)
    handwritten = {
        normalize(m[1])
        for line in user_text.splitlines()
        if (m := re.fullmatch(r"\s*(?:[-*+]\s+)?([^=：:]{1,40})[=：:]\s*\S.*", line))
    }

    def rank(item: Profile) -> tuple[bool, bool]:
        return item.status == "declared", bool(item.workspace)

    output = []
    for key, group in groupby(sorted(claims, key=lambda p: p.key), key=lambda p: p.key):
        items = list(group)
        best = max((rank(item) for item in items if item.active), default=None)
        winners = [item for item in items if item.active and rank(item) == best]
        values = {normalize(p.signal) for p in winners}
        for item in items:
            if item.status == "rejected":
                output.append(item)
                continue
            if key in handwritten:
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
        if not item or (
            item.status != "inferred" and (approve or item.status != "confirmed")
        ):
            raise ValueError("画像不存在、已处理或证据已变化，请重新查看")
        a, b = item.sources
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
