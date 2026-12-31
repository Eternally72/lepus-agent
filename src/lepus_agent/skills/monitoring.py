"""Version-scoped post-release signals from actual loads. No model requests."""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from lepus_agent.events import RunEvents
from lepus_agent.storage.transaction import write_transaction

from .management import plain
from .observations import SCOPED_EVIDENCE
from .policy import SkillPolicy
from .rollouts import REASONS, get_rollout, pause
from .store import SkillRegistry

logger = logging.getLogger(__name__)
PAUSE_TASKS = 2


@dataclass(frozen=True)
class Health:
    loads: int
    failures: int
    tool_failures: int
    corrections: int
    negative_tasks: int

    def label(self) -> str:
        return (
            f"加载 {self.loads} 轮 · 运行失败或超时 {self.failures} 轮 · 工具失败 {self.tool_failures} 次"
            f" · 纠正 {self.corrections} 个任务 · 明确负面反馈 {self.negative_tasks} 个任务"
        )


def health(registry: SkillRegistry, skill: int, version: int) -> Health:
    counts = registry.db.execute(
        """SELECT count(*), count(*) FILTER(WHERE turn_status IN ('timeout','failed')),
                  coalesce(sum((SELECT count(*) FROM run_events e WHERE e.turn_id=u.turn_id
                    AND e.session_id=u.session_id AND e.step>=u.loaded_step AND e.kind='tool.failed'
                    AND e.tool_name!='skill_view')),0)
           FROM skill_usage u WHERE workspace=? AND skill_id=? AND skill_version=?
             AND loaded_step IS NOT NULL AND NOT EXISTS
               (SELECT 1 FROM skill_invalid_turns f WHERE f.turn_id=u.turn_id)""",
        (registry.workspace, skill, version),
    ).fetchone()
    # S31 resolves follow-ups to the skill actually loaded, including retries.
    # Keep the latest explicit verification and the latest live S05 rating per task.
    feedback = registry.db.execute(
        SCOPED_EVIDENCE
        + """
        , tasks AS (
            SELECT t.task_id, max(o.source='correction') AS corrected,
                   max(o.outcome='unhelpful') AS unhelpful,
                   max(o.id) FILTER (WHERE o.outcome='reported_fail') AS failed,
                   max(o.id) FILTER (WHERE o.outcome='reported_pass') AS passed
            FROM evidence o JOIN scope t ON t.turn_id=o.target_turn_id
            WHERE t.skill_id=:skill AND t.skill_version=:version
              AND o.source IN ('correction','feedback','verification')
            GROUP BY t.task_id
        ) SELECT count(*) FILTER(WHERE corrected),
                 count(*) FILTER(WHERE unhelpful OR failed>coalesce(passed,0)) FROM tasks""",
        {
            "workspace": registry.workspace,
            "session": None,
            "skill": skill,
            "version": version,
        },
    ).fetchone()
    return Health(*counts, *feedback)


def check_feedback(
    registry: SkillRegistry, turn: str, policy: SkillPolicy
) -> int | None:
    """Pause only a still-active delegated rollout, once, on independent user signals."""
    if not policy.can_rollout:
        return None
    with write_transaction(registry.db):
        row = registry.db.execute(
            """SELECT r.id,s.id,s.version FROM skill_usage u
               JOIN skills s ON s.id=u.skill_id AND s.version=u.skill_version AND s.workspace=u.workspace
               JOIN skill_rollouts r ON r.skill_id=s.id AND r.version=s.version
               WHERE s.workspace=? AND s.enabled=1 AND s.owner='agent' AND u.loaded_step IS NOT NULL
                 AND u.turn_id=? AND NOT EXISTS (
                   SELECT 1 FROM skill_rollout_actions a WHERE a.rollout_id=r.id AND a.actor='agent'
                 )""",
            (registry.workspace, turn),
        ).fetchone()
        if row and health(registry, row[1], row[2]).negative_tasks >= PAUSE_TASKS:
            pause(registry, row[0], "negative_tasks")
            return row[0]
    return None


def monitor_turn(
    db: sqlite3.Connection,
    home: Path,
    workspace: Path,
    events: RunEvents,
    policy: SkillPolicy,
) -> None:
    if not policy.can_rollout:
        return
    try:
        failure = db.execute(
            """SELECT target_turn_id FROM skill_observations
               WHERE turn_id=? AND source='verification' AND outcome='reported_fail'""",
            (events.turn_id,),
        ).fetchone()
        if failure:
            number = check_feedback(
                SkillRegistry(db, home, workspace), failure[0], policy
            )
            if number is not None:
                events.emit("skill.paused", detail=str(number))
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("代批技能运行检查失败（%s）", type(exc).__name__)


def rollout_list(
    registry: SkillRegistry,
    *,
    number: int | None = None,
    empty: str = "当前项目暂无代批发布记录",
) -> str:
    rows = registry.db.execute(
        f"""SELECT r.id,s.name,r.base_version,r.version,r.decision_id,s.version,s.enabled,{registry.hold_expression}
           FROM skill_rollouts r JOIN skills s ON s.id=r.skill_id
           WHERE s.workspace=? AND (? IS NULL OR r.id=?) ORDER BY r.id DESC""",
        (registry.workspace, number, number),
    )
    lines = []
    for identifier, name, base, version, decision, current, enabled, held in rows:
        state = "已启用" if enabled else "已停用"
        if current != version:
            state = "已有后续版本"
        elif held:
            state = "来源示范已暂停"
        lines.append(
            f"代批发布 #{identifier} · project/{name} v{base} → v{version} · 判定 #{decision} · {state}"
        )
    return plain("\n".join(lines)) or empty


def describe_rollout(registry: SkillRegistry, number: int) -> str:
    record = get_rollout(registry, number)
    generation, approval, reports = registry.db.execute(
        """SELECT d.generation_id,json_extract(d.policy,'$.approval'),d.reports
           FROM skill_release_decisions d JOIN skill_generations g ON g.id=d.generation_id
           WHERE d.id=? AND g.workspace=?""",
        (record.decision_id, registry.workspace),
    ).fetchone()
    lines = [
        rollout_list(registry, number=number),
        f"候选 #{generation} · 评估报告 {reports} · 代批策略 {approval}",
        f"{datetime.fromtimestamp(record.published_at):%Y-%m-%d %H:%M:%S} · {record.edits} 条替换 · 本次冷却至 {record.next_allowed}",
        f"原文 {record.base_hash}",
        "发布 " + record.content_hash,
    ]
    for version in (record.base_version, record.version):
        stats = health(registry, record.skill_id, version)
        lines.append(f"v{version} · {stats.label()}")
    for action, actor, reason, version, stamp in registry.db.execute(
        """SELECT action,actor,reason,version,created_at FROM skill_rollout_actions
           WHERE rollout_id=? ORDER BY id""",
        (number,),
    ):
        verb = "停用" if action == "pause" else "恢复为"
        lines.append(
            f"{datetime.fromtimestamp(stamp):%Y-%m-%d %H:%M:%S} · {actor} {verb} v{version} · {REASONS[reason]}"
        )
    if registry.db.execute(
        "SELECT 1 FROM skill_withdrawn_versions WHERE skill_id=? AND version=?",
        (record.skill_id, record.version),
    ).fetchone():
        lines.append("来源记忆已纠正或遗忘，该版本已撤回")
    elif registry.get(record.skill_id).version == record.version:
        lines.extend(
            [
                f"紧急停用   /learn pause {number} safety",
                f"恢复发布前内容并停用   /learn restore {number} regression",
            ]
        )
    return plain("\n".join(lines))
