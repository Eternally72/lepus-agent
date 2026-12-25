"""Local publication and reversible changes for session memories."""

import re
from uuid import uuid4

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import new_transaction

from .cards import Draft, save_card
from .changes import matches_value, retire
from .choices import retraction, stated_choice
from .policy import MemoryPolicy
from .store import COLUMNS, TABLES, AtomicStore, Memory

# A target selected by the model alone never closes a previous plan.
_FINAL = re.compile(
    r"(?:已(?:经)?|确定|确认)(?:取消|延期|改期|改到|改为|完成|结束)|"
    r"(?:取消|延期|改期|完成|结束)了|\b(?:has been|was|is) (?:cancell?ed|rescheduled|postponed|completed)\b",
    re.IGNORECASE,
)
_UNCERTAIN = re.compile(
    r"没|未|不|否|可能|打算|如果|[？?]|\b(?:might|not|if|never|maybe)\b", re.IGNORECASE
)


def _protected(store: AtomicStore, item: Memory) -> bool:
    return (
        item.status() != "active"
        or item.version != item.latest
        or item.confirmed_at is not None
        or item.importance is not None
        or item.confidence is not None
        or item.valid_until is not None
        or store.db.execute(
            "SELECT 1 FROM profile_reviews WHERE ? IN (first_version, second_version)",
            (item.rowid,),
        ).fetchone()
        is not None
    )


def can_publish(store: AtomicStore, draft: Draft, quotes: str) -> bool:
    if len(quotes) > 2000 or "\0" in quotes:
        return False
    if draft.decision.action == "add":
        return True
    if len(draft.decision.targets) != 1 or draft.restored:
        return False
    old = draft.decision.targets[0]
    projects = [name for kind, name in draft.entities if kind == "project"]
    if old.valid_from >= draft.turns[-1].stated_at or _protected(store, old):
        return False
    if draft.continues == old.rowid and draft.decision.action == "update":
        return len(projects) <= 1
    if len(projects) != 1:
        return False
    if not store.db.execute(
        """SELECT 1 FROM memory_auto_saves JOIN memory_entities USING(version_id)
           WHERE version_id=? AND kind='project' AND name=?""",
        (old.rowid, projects[0]),
    ).fetchone():
        return False
    if draft.decision.action == "correct":
        # Require both statements to identify the same choice without model labels.
        prior = stated_choice(old.content)
        change = retraction(quotes)
        return bool(
            prior
            and change
            and prior.entity == change[0]
            and normalize(prior.value) == normalize(change[1])
            and not store.db.execute(
                "SELECT 1 FROM memory_card_inputs WHERE parent=? OR child=?",
                (old.rowid, old.rowid),
            ).fetchone()
        )
    text = draft.turns[-1].quote
    clauses = [
        part for part in re.split(r"[。！？!?，,；;\n]", text) if _FINAL.search(part)
    ]
    if draft.decision.action != "update" or old.kind != "plan" or len(clauses) != 1:
        return False
    clause = normalize(clauses[0])
    if not draft.subject or draft.subject not in clause or _UNCERTAIN.search(clause):
        return False
    # Don't let a second project's cancellation close a still-active plan.
    project = projects[0]
    if matches_value(project, clause):
        return True
    return (
        len(draft.turns) >= 2
        and matches_value(project, draft.turns[-2].quote)
        and matches_value(draft.subject, draft.turns[-2].quote)
        and any(marker + draft.subject in clause for marker in ("本次", "这次", "这场"))
        and "项目" not in clause
    )


def publish(store: AtomicStore, draft: Draft, quotes: str, batch: str) -> Memory:
    # Let the model group turns. Store user words including conditions and denials.
    last = draft.turns[-1]
    action = draft.decision.action
    old = draft.decision.targets[0] if draft.decision.targets else None
    item = save_card(
        store,
        last.source.session_id,
        "auto-" + uuid4().hex,
        draft.binding,
        quotes,
        draft.kind,
        draft.signal,
        draft.occurred_at,
        aliases=[draft.title] if draft.operation == "note" else None,
        valid_from=old.valid_from if old and action == "correct" else last.stated_at,
    )
    if old:
        retire(store, old, item, action)
    store.db.execute("INSERT INTO memory_auto_saves VALUES(?,?)", (item.rowid, batch))
    return item


def _latest(
    store: AtomicStore, policy: MemoryPolicy
) -> list[tuple[Memory, int | None, str | None]]:
    if policy.architecture != "session" or policy.read == "off":
        raise ValueError("请先启用会话记忆读取")
    rows = store.db.execute(
        f"""SELECT {COLUMNS}, c.previous, c.action FROM {TABLES}
            JOIN memory_auto_saves a ON a.version_id=v.id
            LEFT JOIN memory_changes c ON c.replacement=v.id
            WHERE m.workspace=? AND a.batch=(
                SELECT a.batch FROM {TABLES} JOIN memory_auto_saves a ON a.version_id=v.id
                WHERE m.workspace=? ORDER BY v.id DESC LIMIT 1)
            ORDER BY v.id DESC""",
        (store.workspace, store.workspace),
    )
    return [(store.memory(row[:-2]), row[-2], row[-1]) for row in rows]


def automatic_changes(store: AtomicStore, policy: MemoryPolicy) -> str:
    lines = []
    for item, _, action in _latest(store, policy):
        label = {"update": "更新", "correct": "更正", None: "新增"}[action]
        if item.status() != "active" or item.version != item.latest:
            label = "已失效"
        lines.append(f"{label} · {item.content}")
    return "最近一批自动保存\n" + "\n".join(lines) if lines else "暂无自动保存的记忆"


def undo_automatic(store: AtomicStore, policy: MemoryPolicy) -> str:
    """Withdraw only the latest batch. Never cascade into a later human edit."""
    if policy.write == "off":
        raise ValueError("已关闭长期记忆写入")
    with new_transaction(store.db, write=True):
        items = _latest(store, policy)
        if not items:
            return "暂无自动保存的记忆"
        if all(item.closed_by == "corrected" for item, _, _ in items):
            return "最近一批已撤销或失效"
        ids = {item.rowid for item, _, _ in items}
        for item, previous, action in items:
            if _protected(store, item) or any(
                child not in ids
                for (child,) in store.db.execute(
                    "SELECT child FROM memory_card_inputs WHERE parent=?", (item.rowid,)
                )
            ):
                raise ValueError("最近一批已被修改或引用，无法整批撤销")
            if previous is not None:
                changed = store.db.execute(
                    """UPDATE memory_versions SET closed_by=NULL, valid_until=NULL
                       WHERE id=? AND closed_by=? AND valid_until IS ?
                       AND EXISTS (SELECT 1 FROM memories m WHERE m.id=memory_versions.memory_id
                         AND m.workspace=? AND NOT m.archived AND m.version=memory_versions.version)""",
                    (
                        previous,
                        "superseded" if action == "update" else "corrected",
                        item.valid_from if action == "update" else None,
                        store.workspace,
                    ),
                )
                if not changed.rowcount:
                    raise ValueError("旧记忆已失效，无法整批撤销")
                store.db.execute(
                    "DELETE FROM memory_changes WHERE replacement=?", (item.rowid,)
                )
            store.db.execute(
                "UPDATE memory_versions SET closed_by='corrected' WHERE id=?",
                (item.rowid,),
            )
    return f"已撤销最近一批自动保存的 {len(items)} 条记忆，聊天历史保留。"
