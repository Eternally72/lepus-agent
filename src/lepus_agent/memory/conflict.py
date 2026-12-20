"""Local candidate matching. An extraction response never selects a memory ID."""

from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize

from .claims import Claim, identify, review_action
from .store import COLUMNS, TABLES, AtomicStore, Memory


@dataclass(frozen=True)
class Decision:
    action: str = "add"
    targets: tuple[Memory, ...] = ()

    @property
    def versions(self) -> tuple[tuple[str, int], ...]:
        return tuple((m.id, m.version) for m in self.targets)


def propose(
    store: AtomicStore,
    content: str,
    evidence: str,
    kind: str,
    signal: str,
    claim: Claim | None,
    *,
    tentative: bool,
) -> Decision:
    """Only current project versions can be candidates for a reviewed change."""
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT {COLUMNS}, c.slot, c.value_hash FROM {TABLES}
        LEFT JOIN memory_claims c ON c.version_id=v.id
        WHERE {where} AND m.workspace=? AND v.version=m.version AND v.declared=0
        AND ((v.content=? AND m.kind=? AND v.signal=?) OR c.slot=? OR
             (c.slot IS NULL AND instr(lower(v.content),lower(?))>0
                             AND instr(lower(v.content),lower(?))>0))
        ORDER BY (v.content=?) DESC,v.id DESC""",
        (
            *params,
            store.workspace,
            content,
            kind,
            signal,
            claim.key if claim else None,
            claim.entity if claim else None,
            claim.attribute if claim else None,
            content,
        ),
    )
    matches = []
    duplicate = None
    for row in rows:
        item = store.memory(row[:-2])
        key, value = row[-2:]
        # Cross-kind agreement needs a matching attribute and value, not just text.
        same = item.content == content and item.kind == kind
        if not same and claim:
            if key is None:
                # Manual records, imported data and memories from before slot tracking.
                old = identify(item.content, item.content)
                if not old or old.key != claim.key:
                    continue
                value = old.value_hash
            same = value == claim.value_hash
        compatible = item.kind == kind or {item.kind, kind} == {"fact", "decision"}
        if same and compatible and item.signal == signal:
            duplicate = item
        matches.append(item)
        if len(matches) == 8:
            break
    if not matches:
        return Decision()
    action = "conflict"
    # A hypothetical or denied change is not corroboration of the quoted value.
    if len(matches) == 1 and not tentative:
        if duplicate:
            action = "noop" if store.turn_id in store.sources(duplicate) else "merge"
        else:
            action = review_action(evidence)
    return Decision(action, tuple(matches))


def apply_decision(
    store: AtomicStore,
    decision: Decision,
    *,
    action: str | None,
    target_memory_id: str | None,
    target_version: int | None,
    operation: str,
    content: str,
    kind: str,
    topics: tuple[str, ...],
    domain: str,
    signal: str,
) -> Memory:
    if action in ("update", "correct"):
        old = next((m for m in decision.targets if m.id == target_memory_id), None)
        if not old or type(target_version) is not int or old.version != target_version:
            raise ValueError("目标记忆或版本与审核内容不符，请重新查看候选")
        if decision.action in ("merge", "noop"):
            raise ValueError("相同内容无需更新版本")
        return store.revise(
            old.id,
            old.version,
            content,
            correction=action == "correct",
            operation=operation,
            aliases=list(
                dict.fromkeys([*old.aliases, *(normalize(t) for t in topics)])
            )[:10],
            valid_until=old.valid_until,
            domain=domain or old.domain,
            signal=signal,
        )
    if target_memory_id is not None or target_version is not None:
        raise ValueError("仅更新和纠错需要指定目标版本")
    if action is not None and action != decision.action:
        raise ValueError("候选操作已变化，请重新审核")
    if decision.action in ("merge", "noop"):
        (old,) = decision.targets
        if decision.action == "noop":
            return old
        return store.merge_source(old.id, old.version, operation=operation)
    if decision.action != "add":
        raise ValueError(
            "存在相关旧事实，请明确选择 update 或 correct 并指定目标 ID 和版本，或拒绝候选"
        )
    return store.record(
        content,
        kind=kind,
        aliases=list(topics),
        domain=domain,
        signal=signal,
        operation=operation,
    )
