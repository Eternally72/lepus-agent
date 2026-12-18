"""Generate reproducible, isolated S41 candidates. No file writes or model calls."""

import json
from dataclasses import asdict, dataclass, replace
from time import time

from lepus_agent.learning.sources import sensitive
from lepus_agent.storage.transaction import write_transaction

from .composition import compose_edits, new_document
from .edits import Edit
from .management import plain, source_diff
from .models import SkillDocument, text_hash
from .policy import SkillPolicy
from .proposals import Proposal
from .releases import check_import
from .reviews import accepted
from .store import SkillRegistry
from .versions import SkillVersion


@dataclass(frozen=True)
class SkillCandidate:
    id: int
    target: str
    proposals: tuple[Proposal, ...]
    base: SkillVersion | None
    document: SkillDocument
    edits: tuple[Edit, ...]

    @property
    def label(self) -> str:
        action = (
            f"v{self.base.version} · {len(self.edits)} 条局部修改"
            if self.base
            else "新建项目技能草稿"
        )
        return f"候选 #{self.id} · {self.target} · {action}"

    def describe(self, registry: SkillRegistry | None = None) -> str:
        lines = [
            _summary(registry, self) if registry else self.label,
            "仅预览生成快照。用 /learn evaluations 和 /learn decisions 核对记录是否有效。",
        ]
        for item in self.proposals:
            group = item.procedure
            target = "新建"
            if item.rule:
                action = (
                    f"在步骤 #{item.number} 后新增"
                    if item.action == "insert"
                    else f"替换步骤 #{item.number}"
                )
                target = f"{action} · 规则 {item.rule.id} · 修订 {item.rule.revision}"
            lines.append(
                f"{group.key} · {target} · {len(group.evidence)} 个任务 · {group.sessions} 个会话"
            )
        lines.append(f"SHA-256   {self.document.content_hash}")
        if self.base:
            lines.extend(
                [
                    "",
                    source_diff(
                        self.base.document.source,
                        self.document.source,
                        f"{self.target} v{self.base.version}",
                        "候选",
                    ),
                ]
            )
        lines.extend(["", "完整候选 SKILL.md", self.document.source])
        return plain("\n".join(lines).replace("\r\n", "\n"))


def _inputs(registry: SkillRegistry) -> dict[str, Proposal]:
    return {item.snapshot(registry): item for item in accepted(registry)}


def _select(active: dict[str, Proposal], selectors: tuple[str, ...]) -> list[str]:
    """A qualified name selects a whole batch. Explicit keys select a subset."""
    if len(selectors) == 1 and selectors[0].startswith(("project/", "global/")):
        matches = [digest for digest, p in active.items() if p.ref == selectors[0]]
    else:
        keys = set(selectors)
        matches = [digest for digest, p in active.items() if p.procedure.key in keys]
        if (
            len(keys) != len(selectors)
            or len(matches) != len(keys)
            or {active[digest].procedure.key for digest in matches} != keys
        ):
            raise ValueError("请指定不重复且仍有效的已采纳提案标识")
    if not matches:
        raise ValueError("未找到有效的已采纳提案，请查看 /learn proposals all")
    return sorted(matches)


def _build(
    registry: SkillRegistry, items: tuple[Proposal, ...]
) -> tuple[SkillCandidate, str]:
    if not items or len({item.ref for item in items}) != 1:
        raise ValueError("只能合并针对同一技能的提案")
    first = items[0]
    if first.action == "create":
        if len(items) != 1 or first.ref:
            raise ValueError("新建技能请逐项生成")
        doc = new_document(first)
        folder = registry.project_dir / doc.name
        if (
            folder.resolve() != folder
            or folder.exists()
            or folder.is_symlink()
            or registry.db.execute(
                """SELECT 1 FROM skills WHERE name=? AND workspace IN ('',?)
               UNION ALL SELECT 1 FROM skill_candidates WHERE name=? AND workspace=?""",
                (doc.name, registry.workspace, doc.name, registry.workspace),
            ).fetchone()
        ):
            raise ValueError("候选名称已被占用，请先核对现有技能和草稿")
        return SkillCandidate(0, f"project/{doc.name}", items, None, doc, ()), ""

    current = registry.get(first.ref)
    if not current.enabled or current.version != first.version:
        raise ValueError("候选基础版本已变化或停用")
    registry._check_file(current)
    base = registry.snapshot(current.id, version=current.version)
    if sensitive(base.document.source):
        raise ValueError("基础技能含疑似凭据，请先移除")
    doc, edits = compose_edits(base, items)
    inventory = (
        check_import(registry, current, doc) if current.origin == "imported" else None
    )
    # Files can change outside SQLite while the batch is being built.
    registry._check_file(current)
    if registry.get(current.id) != current:
        raise ValueError("候选基础版本发生变化，请重新核对")
    # Include untouched rules, source inventory and ownership in the binding.
    binding = text_hash(
        json.dumps(
            [
                current.id,
                current.version,
                current.origin,
                current.owner,
                current.content_hash,
                inventory,
                [asdict(rule) for rule in base.rules],
            ]
        )
    )
    return SkillCandidate(0, first.ref, items, base, doc, edits), binding


def generate(
    registry: SkillRegistry, *selectors: str, policy: SkillPolicy
) -> SkillCandidate:
    """Check the live S34 approvals in the same transaction as the receipt."""
    if not policy.observing:
        raise ValueError("生成候选请开启技能观察 LEPUS_SKILL_LEARNING=review")
    db = registry.db
    with write_transaction(db):
        active = _inputs(registry)
        keys = _select(active, selectors)
        snapshots = json.dumps(keys)
        candidate, binding = _build(registry, tuple(active[key] for key in keys))
        row = db.execute(
            """SELECT id,base_hash,candidate_hash FROM skill_generations
               WHERE workspace=? AND snapshots=?""",
            (registry.workspace, snapshots),
        ).fetchone()
        if row:
            if row[1:] != (binding, candidate.document.content_hash):
                raise ValueError("同一证据的基础或候选内容已变化，不能重新生成")
            return replace(candidate, id=row[0])
        number = db.execute(
            """INSERT INTO skill_generations(workspace,snapshots,base_hash,candidate_hash,created_at)
               VALUES(?,?,?,?,?)""",
            (
                registry.workspace,
                snapshots,
                binding,
                candidate.document.content_hash,
                time(),
            ),
        ).lastrowid
        return replace(candidate, id=number)


def _restore(
    registry: SkillRegistry, active: dict[str, Proposal], row: tuple
) -> SkillCandidate:
    number, snapshots, binding, digest = row
    try:
        keys = json.loads(snapshots)
        if not isinstance(keys, list) or sorted(set(keys)) != keys:
            raise ValueError
        items = tuple(active[key] for key in keys)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("候选依据已失效，请重新查看 /learn proposals all") from exc
    candidate, actual = _build(registry, items)
    if binding != actual or digest != candidate.document.content_hash:
        raise ValueError("候选校验失败，基础版本、规则或内容已变化")
    return replace(candidate, id=number)


def load_candidate(registry: SkillRegistry, number: int) -> SkillCandidate:
    """Reconstruct the exact bytes for preview or subsequent isolated evaluation."""
    row = registry.db.execute(
        """SELECT id,snapshots,base_hash,candidate_hash FROM skill_generations
           WHERE id=? AND workspace=?""",
        (number, registry.workspace),
    ).fetchone()
    if not row:
        raise ValueError("当前项目未找到该候选")
    return _restore(registry, _inputs(registry), row)


def _summary(registry: SkillRegistry, candidate: SkillCandidate) -> str:
    # Point to the audit records without implying that a previous verdict is still valid.
    report, decision = registry.db.execute(
        """SELECT (SELECT MAX(id) FROM skill_evaluations WHERE generation_id=?),
                  (SELECT MAX(id) FROM skill_release_decisions WHERE generation_id=?)""",
        (candidate.id, candidate.id),
    ).fetchone()
    status = f"最近评估记录 #{report}" if report else "待评测"
    if decision:
        status += f" · 最近判定记录 #{decision}"
    return f"{candidate.label} · {status}"


def candidate_list(registry: SkillRegistry) -> str:
    rows = registry.db.execute(
        """SELECT id,snapshots,base_hash,candidate_hash FROM skill_generations
           WHERE workspace=? ORDER BY id DESC""",
        (registry.workspace,),
    ).fetchall()
    if not rows:
        return "当前项目暂无已生成的技能候选"
    active = _inputs(registry)
    lines = []
    for row in rows:
        try:
            lines.append(_summary(registry, _restore(registry, active, row)))
        except ValueError:
            lines.append(f"候选 #{row[0]} · 已失效")
    return plain("\n".join(lines))
