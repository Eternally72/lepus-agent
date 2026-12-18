"""Project-local maintenance history. No prompts, source text, paths or raw exceptions."""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from time import time

from lepus_agent.storage.transaction import write_transaction

from .management import plain, state_label
from .store import SkillInfo, SkillRegistry

logger = logging.getLogger(__name__)
_RESULTS = {"ok": "完成", "issues": "待核对", "unchanged": "无变化", "failed": "失败"}
_HISTORY_SIZE = 20


@dataclass
class MaintenanceRun:
    registry: SkillRegistry
    operation: str
    trigger: str
    items: dict[int, tuple[SkillInfo, str]] = field(default_factory=dict)

    def note(self, item: SkillInfo, evidence: str = "") -> None:
        self.items[item.id] = item, evidence

    def save(
        self,
        result: str,
        *,
        undo: str | None = None,
        cursor: int | None = None,
        failure: str = "",
    ) -> int:
        """Join the action's write transaction. A failed append aborts the action."""
        db = self.registry.db
        with write_transaction(db):
            number = db.execute(
                """INSERT INTO skill_maintenance_runs(workspace,created_at,trigger,operation,result,undo,next_id)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    self.registry.workspace,
                    time(),
                    self.trigger,
                    self.operation,
                    result,
                    undo,
                    cursor,
                ),
            ).lastrowid
            for item, detail in self.items.values():
                # On rollback a planned change is not evidence of a committed result.
                evidence = state_label(item)
                if result != "failed" and detail:
                    evidence += " · " + detail
                if failure:
                    evidence += " · " + failure
                db.execute(
                    """INSERT INTO skill_maintenance_items
                       SELECT ?,?,?,?,coalesce(max(id),0) FROM skill_enable_events WHERE skill_id=?""",
                    (number, item.id, item.version, evidence, item.id),
                )
        return number


@contextmanager
def recording(
    registry: SkillRegistry, operation: str, trigger: str = "manual"
) -> Iterator[MaintenanceRun]:
    run = MaintenanceRun(registry, operation, trigger)
    try:
        yield run
    except Exception as cause:
        # By now the mutation has rolled back. Preserve the original exception
        # even if disk space or database availability also prevents logging.
        try:
            failure = (
                "数据库写入或读取失败"
                if isinstance(cause, sqlite3.Error)
                else "文件访问失败"
                if isinstance(cause, OSError)
                else "参数或状态校验失败"
                if isinstance(cause, ValueError)
                else "检查中断"
            )
            run.save("failed", failure=failure)
        except sqlite3.Error as exc:
            logger.warning("未能记录技能维护失败（%s）", type(exc).__name__)
        raise


def _can_undo(registry: SkillRegistry, number: int) -> bool:
    # A global skill can change from another project. Do not reveal where.
    return not registry.db.execute(
        """SELECT 1 FROM skill_maintenance_items i JOIN skills s ON s.id=i.skill_id
           WHERE i.run_id=? AND (s.version!=i.version OR s.status='invalid'
             OR i.enable_event!=(SELECT coalesce(max(id),0) FROM skill_enable_events WHERE skill_id=s.id)
             OR EXISTS (
               SELECT 1 FROM skill_maintenance_items j JOIN skill_maintenance_runs r ON r.id=j.run_id
               WHERE j.skill_id=i.skill_id AND j.run_id>i.run_id AND r.undo IS NOT NULL
           ))""",
        (number,),
    ).fetchone()


def history(
    registry: SkillRegistry, number: int | None = None, *, before: int | None = None
) -> str:
    if number is not None and before is not None:
        raise ValueError("请单独使用编号或 --before")
    rows = registry.db.execute(
        """SELECT r.id,created_at,trigger,operation,result,undo,next_id,model_calls,
                  (SELECT count(*) FROM skill_maintenance_items WHERE run_id=r.id)
           FROM skill_maintenance_runs r WHERE workspace=?
           AND (? IS NULL OR r.id=?) AND (? IS NULL OR r.id<?)
           ORDER BY r.id DESC LIMIT ?""",
        (registry.workspace, number, number, before, before, _HISTORY_SIZE + 1),
    ).fetchall()
    if not rows and number is not None:
        raise ValueError("当前项目未找到该维护记录")
    lines = []
    for run_id, stamp, trigger, action, result, undo, cursor, calls, count in rows[
        :_HISTORY_SIZE
    ]:
        reason = "用户主动" if trigger == "manual" else "终端空闲"
        when = datetime.fromtimestamp(stamp).isoformat(sep=" ", timespec="seconds")
        lines.append(
            f"维护 #{run_id} · {when} · {reason} · {action} · {_RESULTS[result]} · {count} 项 · 模型调用 {calls}"
        )
        if number is None:
            continue
        for workspace, name, version, digest, detail in registry.db.execute(
            """SELECT s.workspace,s.name,i.version,v.content_hash,i.evidence
               FROM skill_maintenance_items i JOIN skills s ON i.skill_id=s.id
               JOIN skill_versions v ON v.skill_id=i.skill_id AND v.version=i.version
               WHERE i.run_id=? AND s.workspace IN ('',?) ORDER BY i.skill_id""",
            (run_id, registry.workspace),
        ):
            scope = "project" if workspace else "global"
            lines.append(f"{scope}/{name} v{version} · {digest[:12]} · {detail}")
        if cursor:
            lines.append(f"继续检查   /skills check --after {cursor}")
        if not undo:
            lines.append("未更改技能，无需撤销")
        elif not _can_undo(registry, run_id):
            lines.append("撤销指令已过期，请重新核对当前版本和状态")
        else:
            lines.append(f"撤销前请核对当前状态   {undo}")
            if action == "archive":
                lines.append("恢复后保持停用，需单独确认启用")
    if len(rows) > _HISTORY_SIZE:
        lines.append(
            f"更早的记录   /skills audit --before {rows[_HISTORY_SIZE - 1][0]}"
        )
    return plain("\n".join(lines)) or "当前项目暂无维护记录"
