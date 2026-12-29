"""Review session cards against the exact sources that were queued."""

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from lepus_agent.learning.review import review_one
from lepus_agent.learning.sources import UserSource
from lepus_agent.tracing import Observer, trace_for

from .cards import save_card
from .changes import matches_value, replacement_target, resolve, retire
from .choices import retraction
from .conflict import Decision
from .policy import MemoryPolicy
from .store import AtomicStore, Clock, Memory, system_time, written


@dataclass(frozen=True)
class Candidate:
    id: str
    turn_id: str
    session_id: str
    content: str
    evidence: str
    kind: str
    entity_names: tuple[str, ...]
    signal: str
    _proposal: str = field(repr=False)
    decision: Decision = field(default_factory=Decision)
    stale: bool = False
    occurred_at: float | None = None
    effective_at: float | None = None

    @property
    def can_align(self) -> bool:
        return bool(json.loads(self._proposal).get("alignment"))

    @property
    def action(self) -> str:
        return self.decision.action

    @property
    def targets(self) -> tuple[Memory, ...]:
        return self.decision.targets

    @property
    def requires_choice(self) -> bool:
        return self.action in ("update", "correct", "conflict")

    @property
    def target_memory_id(self) -> str | None:
        return self.targets[0].id if len(self.targets) == 1 else None

    @property
    def target_version(self) -> int | None:
        return self.targets[0].version if len(self.targets) == 1 else None

    def details(self, *, show_ids: bool = True) -> str:
        labels = {
            "add": "新增",
            "update": "更新",
            "correct": "纠错",
            "conflict": "冲突，需确认",
        }
        lines = [
            f"建议操作 · {labels[self.action]}",
            self.content,
            f"原话「{self.evidence}」",
        ]
        binding = json.loads(self._proposal)
        meta = binding["episode"]
        if binding.get("alignment"):
            tag, name, other = binding["alignment"]
            lines.append(
                f"同名实体 {name} · {tag} → {other}（可选，普通批准保留原类型）"
            )
        if binding.get("split"):
            lines.append("已从混合摘要中拆出独立选择，保留本人原话，不生成画像线索。")
        if binding.get("restored"):
            lines.append("引文不完整，已补回对应原话，请核对指代与限定条件。")
        if binding.get("blocked"):
            lines.append("更正与其他内容混在一起，请拒绝混合摘要并单独审核更正。")
        lines.insert(1, f"会话情境 · {meta['title']} · {len(meta['sources'])} 轮")
        lines.extend(f"实体 · {tag} · {name}" for tag, name in meta["entities"])
        if self.occurred_at is not None:
            label = "计划日期" if self.kind == "plan" else "事件日期"
            lines.append(f"{label} {datetime.fromtimestamp(self.occurred_at).date()}")
        if self.effective_at is not None:
            lines.append(f"生效日期 {datetime.fromtimestamp(self.effective_at).date()}")
        for index, old in enumerate(self.targets, 1):
            reference = f"{old.id} v{old.version}" if show_ids else str(index)
            lines.append(f"旧记忆 {reference} · {old.content}")
        if self.stale:
            lines.append("目标已失效或版本已变化，请拒绝此候选后重新核对。")
        elif self.requires_choice and not self.targets:
            lines.append("尚无已审核的更正目标。请先审核早期记录，或拒绝此项。")
        elif self.requires_choice:
            lines.append("更新会保留旧事实的历史有效期。纠错会撤回错误事实。")
        if self.signal:
            lines.append(f"画像线索 {self.signal}（仍需单独确认画像）")
        return "\n".join(lines)

    def describe(self) -> str:
        return f"{self.id} · {self.kind} · 会话 {self.session_id}\n{self.details()}"


def _review_digest(source: UserSource, candidate: Candidate) -> str:
    """Bind the exact user statement and all reviewed fields to this opaque candidate ID."""
    data = [
        source.workspace,
        source.session_id,
        source.turn_id,
        source.original or source.text,
        candidate.id,
        candidate.content,
        candidate.evidence,
        candidate.kind,
        candidate.entity_names,
        "",  # Reserved position in the persisted review digest.
        candidate.signal,
        candidate._proposal,
    ]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def pending(
    db: sqlite3.Connection,
    workspace: Path,
    policy: MemoryPolicy,
    candidate_id: str | None = None,
    *,
    now: Clock = system_time,
) -> list[Candidate]:
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    rows = db.execute(
        """SELECT c.id,c.turn_id,t.session_id,c.content,c.evidence,c.kind,c.entity_names,
        coalesce(c.signal,''),c.proposal
        FROM memory_candidates c JOIN turns t ON t.turn_id=c.turn_id
        WHERE t.workspace=? AND c.status='pending' AND json_type(c.proposal,'$.episode')='object'
        AND (? IS NULL OR c.id=?)
        ORDER BY c.created_at,c.id LIMIT 100""",
        (str(workspace.resolve()), candidate_id, candidate_id),
    )
    result = []
    for row in rows:
        store = AtomicStore(db, workspace, row[1], now=now)
        binding = json.loads(row[8])
        decision, stale = resolve(store, binding)
        result.append(
            Candidate(
                *row[:6],
                tuple(json.loads(row[6])),
                row[7],
                decision=decision,
                stale=stale or binding.get("blocked", False),
                _proposal=row[8],
                occurred_at=binding.get("occurred_at"),
                effective_at=binding.get("effective_at"),
            )
        )
    return result


def match_waiting(store: AtomicStore, policy: MemoryPolicy, card: Memory) -> None:
    """An earlier approval can supply a missing target. Never retarget a pinned proposal."""
    if card.kind not in {"fact", "decision", "preference"}:
        return
    rows = store.db.execute(
        """SELECT e.name FROM memory_entities e WHERE e.version_id=? AND e.kind='project'""",
        (card.rowid,),
    ).fetchall()
    for (name,) in rows:
        project = name.removesuffix("项目") or name
        waiting = store.db.execute(
            """SELECT c.id,c.review_digest FROM memory_candidates c
            JOIN turns t ON t.turn_id=c.turn_id
            WHERE c.status='pending' AND json_type(c.proposal,'$.episode')='object' AND json_extract(c.proposal,'$.seek') IS NOT NULL
            AND json_extract(c.proposal,'$.seek')=? AND t.workspace=?
            AND t.id>(SELECT id FROM turns WHERE turn_id=?)""",
            (project, store.workspace, store.turn_id),
        ).fetchall()
        for key, digest in waiting:
            [candidate] = pending(
                store.db, Path(store.workspace), policy, key, now=store.now
            )
            source = UserSource.load(
                store.db,
                store.workspace,
                candidate.turn_id,
                session_id=candidate.session_id,
            )
            if (
                not source
                or _review_digest(source, candidate) != digest
                or candidate.targets
                or candidate.stale
            ):
                continue
            pair = retraction(source.text)
            if (
                not pair
                or pair[0] != project
                or not matches_value(pair[1], card.content)
            ):
                continue
            binding = json.loads(candidate._proposal)
            binding.update(targets=[[card.id, card.version]], seek=None)
            updated = replace(
                candidate, _proposal=json.dumps(binding, ensure_ascii=False)
            )
            store.db.execute(
                "UPDATE memory_candidates SET proposal=?,review_digest=? WHERE id=?",
                (updated._proposal, _review_digest(source, updated), key),
            )


def decide(
    db: sqlite3.Connection,
    workspace: Path,
    policy: MemoryPolicy,
    candidate_id: str,
    *,
    approve: bool,
    action: str | None = None,
    target_memory_id: str | None = None,
    target_version: int | None = None,
    now: Clock = system_time,
    on_trace: Observer | None = None,
) -> Memory | None:
    if type(approve) is not bool:
        raise ValueError("请明确批准或拒绝候选")
    if policy.write == "off":
        raise ValueError("已关闭长期记忆写入")

    def live():
        for item in pending(db, workspace, policy, candidate_id, now=now):
            yield item.id, item

    trace = trace_for(on_trace if not db.in_transaction else None)
    with (
        trace.span("memory.review", approve=approve) as info,
        review_one(db, candidate_id, live, stale="候选不存在或已经处理") as item,
    ):
        info.update(
            candidate_id=item.id,
            source_turn=item.turn_id,
            suggested_action=item.action,
            targets=item.decision.versions,
        )
        memory = None
        if approve:
            digest = db.execute(
                "SELECT review_digest FROM memory_candidates WHERE id=?", (item.id,)
            ).fetchone()[0]
            if not digest:
                raise ValueError("候选缺少来源校验，请拒绝后重新核对")
            source = UserSource.load(
                db, str(workspace.resolve()), item.turn_id, session_id=item.session_id
            )
            if source is None or _review_digest(source, item) != digest:
                raise ValueError("候选或来源已变化，请拒绝该候选后重新核对")
            if item.stale:
                raise ValueError("目标记忆或版本已变化，请拒绝后重新核对")
            store = AtomicStore(db, workspace, item.turn_id, now=now)
            align = action == "align" and item.can_align
            old = replacement_target(
                item.decision,
                "add" if align else action,
                target_memory_id,
                target_version,
            )
            correcting = old is not None and action == "correct"
            memory = save_card(
                store,
                item.session_id,
                "review-" + item.id,
                item._proposal,
                item.content,
                item.kind,
                item.signal,
                item.occurred_at,
                align=align,
                valid_from=old.valid_from if correcting else item.effective_at,
                valid_until=old.valid_until if correcting else None,
            )
            if old is not None:
                retire(store, old, memory, item.action)
            match_waiting(store, policy, memory)
            info["action"] = action or item.action
            info["operation_id"] = "review-" + item.id
            written(info, memory, "approved")
        else:
            info["outcome"] = "rejected"
        db.execute(
            """UPDATE memory_candidates SET status=?,content=NULL,evidence=NULL,entity_names=NULL,kind=NULL,
                  domain=NULL,signal=NULL,review_digest=NULL,proposal=NULL
                  WHERE id=?""",
            ("approved" if approve else "rejected", item.id),
        )
        return memory
