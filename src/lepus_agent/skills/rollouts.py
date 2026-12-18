"""Release one evaluated S41 batch under S43 authority, with a per-skill cooldown."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from time import time

from lepus_agent.storage.transaction import write_transaction

from .decisions import require_eligible
from .generation import SkillCandidate
from .judgment import ReleasePolicy
from .policy import SkillPolicy
from .publication import publication
from .store import SkillInfo, SkillRegistry

COOLDOWN = 7 * 24 * 60 * 60
REASONS = {
    "regression": "任务退化",
    "safety": "安全风险",
    "cost": "成本异常",
    "manual": "用户主动撤销",
    "negative_tasks": "两个独立任务出现验证失败或明确负面评价",
}


@dataclass(frozen=True)
class Rollout:
    id: int
    skill_id: int
    decision_id: int
    base_version: int
    version: int
    base_hash: str
    content_hash: str
    edits: int
    published_at: float

    @property
    def next_allowed(self) -> str:
        return datetime.fromtimestamp(self.published_at + COOLDOWN).isoformat(
            timespec="seconds"
        )


_SELECT = """SELECT r.id,r.skill_id,r.decision_id,r.base_version,r.version,
                    r.base_hash,r.content_hash,r.edits,r.published_at
             FROM skill_rollouts r JOIN skills s ON s.id=r.skill_id
             WHERE s.workspace=?"""


def get_rollout(registry: SkillRegistry, number: int) -> Rollout:
    row = registry.db.execute(
        _SELECT + " AND r.id=?", (registry.workspace, number)
    ).fetchone()
    if not row:
        raise ValueError("当前项目未找到该代批发布记录")
    return Rollout(*row)


def maintain(
    registry: SkillRegistry, ref: str, version: int, owner: str, *, policy: SkillPolicy
) -> str:
    """An explicit, version-bound owner change. Never infer it from a model or draft."""
    if owner not in {"agent", "user"} or not ref.startswith("project/"):
        raise ValueError("请明确指定项目技能和维护者 agent 或 user")
    with write_transaction(registry.db):
        item = registry._editable(ref, version)
        if item.origin != "learned" or item.owner not in {"user", "agent"}:
            raise ValueError("只能移交当前项目的学习技能")
        if owner == "agent":
            if not policy.can_rollout:
                raise ValueError("请先开启自动学习并选择 assisted 或 auto 代批策略")
            registry._check_file(item)
        if item.owner != owner:
            registry.db.execute(
                "UPDATE skills SET owner=? WHERE id=?", (owner, item.id)
            )
            registry.db.execute(
                """INSERT INTO skill_maintenance(skill_id,version,owner,changed_at)
                   VALUES(?,?,?,?)""",
                (item.id, version, owner, time()),
            )
        return f"{ref} v{version} · 维护者 {owner}，内容和启用状态未变"


def _sources(
    registry: SkillRegistry, item: SkillInfo, candidate: SkillCandidate
) -> None:
    """Keep evidence IDs and loaded ancestors, without copying the underlying prompts."""
    inputs = {
        turn
        for proposal in candidate.proposals
        for evidence in proposal.procedure.evidence
        for turn in (evidence.turn_id, evidence.target_turn_id)
    }
    if not inputs:
        raise ValueError("未找到本次发布的来源")
    # Each rollout already contains its transitive sources. S34 follows loaded
    # drafts recursively, including earlier rollouts on a different skill.
    registry.db.executemany(
        """INSERT OR IGNORE INTO skill_rollout_inputs(skill_id,version,turn_id)
           SELECT :skill,:version,:turn
           UNION ALL
           SELECT :skill,:version,d.turn_id FROM skill_usage u
             JOIN skill_releases r ON r.skill_id=u.skill_id AND r.version<=u.skill_version
             JOIN skill_draft_turns d ON d.draft_id=r.draft_id
             WHERE u.turn_id=:turn AND u.loaded_step IS NOT NULL
           UNION ALL
           SELECT :skill,:version,i.turn_id FROM skill_usage u
             JOIN skill_rollout_inputs i ON i.skill_id=u.skill_id AND i.version=u.skill_version
             WHERE u.turn_id=:turn AND u.loaded_step IS NOT NULL""",
        ({"skill": item.id, "version": item.version, "turn": turn} for turn in inputs),
    )
    if registry.db.execute(
        """SELECT 1 FROM skill_rollout_inputs i JOIN skill_invalid_turns t USING(turn_id)
           WHERE i.skill_id=? AND i.version=? LIMIT 1""",
        (item.id, item.version),
    ).fetchone():
        raise ValueError("发布来源已经失效")


def _eligible(
    registry: SkillRegistry, number: int, policy: ReleasePolicy
) -> SkillCandidate:
    if not policy.skills.can_rollout:
        raise ValueError(
            "代批发布要求 LEPUS_SKILL_LEARNING=auto 并选择 assisted 或 auto 审核策略"
        )
    candidate = require_eligible(registry, number, policy=policy)
    if (
        not candidate.base
        or not candidate.edits
        or any(e.action != "replace" for e in candidate.edits)
    ):
        raise ValueError("仅允许代批已有项目技能的步骤替换")
    return candidate


def rollout(
    registry: SkillRegistry, decision: int, *, load_policy: Callable[[], ReleasePolicy]
) -> str:
    """An explicit local request. No tasks, model calls or waiting under the lock."""
    if registry.db.in_transaction:
        raise ValueError("请在事务外发布技能")
    done = registry.db.execute(
        _SELECT + " AND r.decision_id=?", (registry.workspace, decision)
    ).fetchone()
    if done:
        return f"该判定已用于代批发布 #{done[0]}，未重复写入或启用"
    candidate = _eligible(registry, decision, load_policy())
    current = registry.get(candidate.target)
    if (
        current.workspace != registry.workspace
        or current.owner != "agent"
        or current.origin != "learned"
        or not current.enabled
    ):
        raise ValueError("当前技能没有代批授权")
    doc = candidate.document
    with publication(registry, "project", doc, current=current, activate=True):
        if _eligible(registry, decision, load_policy()) != candidate:
            raise ValueError("判定依据已变化，请重新评估")
        now = time()
        prior = registry.db.execute(
            _SELECT + " AND r.skill_id=? ORDER BY r.version DESC LIMIT 1",
            (registry.workspace, current.id),
        ).fetchone()
        if prior and now < prior[-1] + COOLDOWN:
            raise ValueError(
                f"同一技能代批间隔至少 7 天，下次可发布时间 {Rollout(*prior).next_allowed}"
            )
        item = registry._save("project", doc, None, rollout=True)
        if item.version != current.version + 1 or item.content_hash != doc.content_hash:
            raise ValueError("候选未产生预期版本")
        _sources(registry, item, candidate)
        number = registry.db.execute(
            """INSERT INTO skill_rollouts(skill_id,decision_id,base_version,version,
               base_hash,content_hash,edits,published_at) VALUES(?,?,?,?,?,?,?,?)""",
            (
                item.id,
                decision,
                current.version,
                item.version,
                current.content_hash,
                doc.content_hash,
                len(candidate.edits),
                now,
            ),
        ).lastrowid
    return (
        f"代批发布 #{number} · {item.ref} v{current.version} → v{item.version}（已启用）\n"
        f"查看发布与使用情况   /learn rollout-info {number}"
    )


def _action(
    registry: SkillRegistry, record: Rollout, action: str, reason: str, version: int
) -> None:
    actor = "agent" if reason == "negative_tasks" else "user"
    registry.db.execute(
        """INSERT INTO skill_rollout_actions(rollout_id,action,actor,reason,version,created_at)
           VALUES(?,?,?,?,?,?)""",
        (record.id, action, actor, reason, version, time()),
    )


def _active_version(registry: SkillRegistry, record: Rollout) -> SkillInfo:
    item = registry._editable(record.skill_id, record.version)
    if item.content_hash != record.content_hash or item.origin != "learned":
        raise ValueError("当前技能与代批发布记录不符")
    return item


def pause(registry: SkillRegistry, number: int, reason: str) -> str:
    """A safe stop does not require valid file contents or continued write authority."""
    if reason not in REASONS:
        raise ValueError("无效的暂停原因")
    with write_transaction(registry.db):
        record = get_rollout(registry, number)
        current = _active_version(registry, record)
        if not current.enabled:
            return f"{current.ref} v{current.version} 已停用"
        registry.set_enabled(current.id, False, version=current.version)
        _action(registry, record, "pause", reason, current.version)
    return f"已停用 {current.ref} v{current.version} · {REASONS[reason]}"


def restore(registry: SkillRegistry, number: int, reason: str) -> str:
    """Only the exact, previously enabled parent of this rollout is a recovery target."""
    if reason not in REASONS or reason == "negative_tasks":
        raise ValueError("无效的恢复原因")
    record = get_rollout(registry, number)
    current = _active_version(registry, record)
    prior = registry.snapshot(current.id, version=record.base_version)
    if prior.document.content_hash != record.base_hash:
        raise ValueError("发布前快照已变化，请先核对")
    with publication(registry, "project", prior.document, current=current):
        if (
            get_rollout(registry, number) != record
            or registry.snapshot(current.id, version=record.base_version) != prior
            or registry.snapshot(current.id).parent_version != record.base_version
        ):
            raise ValueError("发布记录或基础版本已变化")
        item = registry._save(
            "project", prior.document, None, rollback_from=record.base_version
        )
        _action(registry, record, "restore", reason, item.version)
    return (
        f"已从 v{record.base_version} 恢复 {item.ref} 为 v{item.version}（未启用） · {REASONS[reason]}\n"
        f"核对后启用   /skills enable {item.ref} {item.version}"
    )
