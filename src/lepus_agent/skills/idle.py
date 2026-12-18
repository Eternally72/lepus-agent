"""One opt-in, local-only page per uninterrupted wait for terminal input."""

import logging
from pathlib import Path
from threading import Timer
from time import time

from lepus_agent.application.inspection import inspect_skills
from lepus_agent.application.runtime import Operation, open_runtime
from lepus_agent.config import environment, profile_home, skill_policy
from lepus_agent.storage.database import STATE_FILE
from lepus_agent.tools import Permission

from .checks import IDLE_ITEMS
from .store import SkillRegistry

logger = logging.getLogger(__name__)
WAIT_SECONDS = 60
RECHECK_SECONDS = 86400


class IdleMaintenance:
    def __init__(
        self,
        home: Path,
        overrides: dict[str, Permission],
        memory_options: dict[str, str] | None,
        activation: str | None,
    ):
        self.home = home
        self.workspace = Path.cwd()
        self.overrides = overrides
        self.memory_options = memory_options
        self.activation = activation
        self.timer: Timer | None = None

    def _enabled(self) -> bool:
        values = environment()
        if (values.get("LEPUS_SKILL_IDLE_CHECK") or "").strip().lower() != "true":
            return False
        policy = skill_policy(values, self.activation)
        return (
            policy.activation != "off"
            and policy.learning != "off"
            and self.home == profile_home()
            and Path.cwd() == self.workspace
            and (self.home / STATE_FILE).is_file()
        )

    def schedule(self) -> None:
        self.cancel()
        try:
            if self._enabled():
                self.timer = Timer(WAIT_SECONDS, self.check)
                self.timer.daemon = True
                self.timer.start()
        except Exception as exc:  # noqa: BLE001 - optional background work cannot end a turn
            logger.warning("未能安排空闲检查（%s）", type(exc).__name__)

    def cancel(self) -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def check(self) -> None:
        # Never share a SQLite connection or a session lock with a live turn.
        try:
            if not self._enabled():
                return
            with open_runtime(self.home, operation=Operation.IDLE) as db:
                db.execute("PRAGMA busy_timeout=50")
                previous = db.execute(
                    """SELECT created_at,next_id,result FROM skill_maintenance_runs
                       WHERE workspace=? AND trigger='idle' ORDER BY id DESC LIMIT 1""",
                    (str(self.workspace.resolve()),),
                ).fetchone()
                cursor = 0
                if previous:
                    stamp, cursor, status = previous
                    delay = (
                        3600
                        if status == "failed"
                        else WAIT_SECONDS
                        if cursor
                        else RECHECK_SECONDS
                    )
                    if time() - stamp < delay:
                        return
                registry = SkillRegistry(db, self.home, self.workspace)
                inspect_skills(
                    registry,
                    overrides=self.overrides,
                    memory_options=self.memory_options,
                    limit=IDLE_ITEMS,
                    after=cursor or 0,
                    idle=True,
                )
        except Exception as exc:  # noqa: BLE001 - optional background work cannot end a turn
            logger.warning("技能空闲检查失败（%s）", type(exc).__name__)
