"""Finish committed withdrawals on the owning profile connection."""

import logging
import sqlite3

from lepus_agent.skills import publication

logger = logging.getLogger(__name__)


class ProfileConnection(sqlite3.Connection):
    """Attach the application's post-commit action to this profile only."""

    def finish_forget(self) -> None:
        # The withdrawals and pending flags have already committed. Even a
        # failure reading the queue must not report failure of the deletion.
        try:
            publication.clean_forgotten(self)
        except OSError, ValueError, sqlite3.Error:
            logger.warning("技能文件清理尚未完成，下次打开资料库时重试")
