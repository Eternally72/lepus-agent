"""Optional cumulative token limits, separate from the diagnostic retention policy."""

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.migrations import validate_home
from lepus_agent.core.context import ContextBudget
from lepus_agent.provider.base import Message, ProviderError, TokenUsage
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tools.base import ToolDefinition
from lepus_agent.tracing import Trace

from .scope import scope_key

logger = logging.getLogger(__name__)
_LABELS = {"run": "本轮", "project": "项目", "session": "会话"}


class TokenLimitExceeded(ProviderError):
    """A request was refused locally, before dispatch."""


@dataclass(frozen=True)
class TokenLimits:
    run: int | None = None
    session: int | None = None
    project: int | None = None

    @classmethod
    def from_values(cls, values: dict[str, str | None]) -> TokenLimits | None:
        configured = {}
        for scope in _LABELS:
            name = f"LEPUS_{scope.upper()}_TOKEN_LIMIT"
            value = (values.get(name) or "").strip()
            if value:
                if not value.isdecimal() or len(value) > 16:
                    raise ValueError(f"{name} 应为非负整数")
                configured[scope] = int(value)
        return cls(**configured) if configured else None

    def __post_init__(self):
        for limit in (self.run, self.session, self.project):
            if limit is not None and (
                type(limit) is not int or not 0 <= limit <= 10**15
            ):
                raise ValueError("Token 配额应为 0 到 10^15 范围内的整数")


@dataclass(frozen=True)
class TokenBalance:
    project: int = 0
    session: int = 0
    project_pending: int = 0
    session_pending: int = 0


def token_balance(
    *, home: Path, workspace: Path, session_id: str | None = None
) -> TokenBalance:
    """Report settled and outstanding tokens. The empty key is reserved for a project."""
    validate_home(home)
    session = scope_key(session_id) if session_id is not None else None
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='token_balances'"
            ).fetchone()
        ):
            return TokenBalance()
        rows = db.execute(
            """SELECT session_key, charged, pending FROM token_balances
               WHERE workspace_key=? AND session_key IN ('',?)""",
            (scope_key(str(workspace.resolve())), session),
        )
        values = {k: (n, p) for k, n, p in rows}
        total, held = values.get("", (0, 0))
        used, pending = values.get(session, (0, 0))
        return TokenBalance(total, used, held, pending)


@dataclass
class TokenMeter:
    limits: TokenLimits
    budget: ContextBudget
    trace: Trace
    db: sqlite3.Connection
    project: str
    session: str
    used: int = 0
    save_usage: Callable[[int], None] | None = None

    def check_available(self) -> None:
        """Do not resume pending work after exhausting a cumulative allowance."""
        if self.limits.run is not None and self.used >= self.limits.run:
            raise TokenLimitExceeded("本轮 Token 配额已用完")
        for scope, key, limit in (
            ("session", self.session, self.limits.session),
            ("project", "", self.limits.project),
        ):
            if limit is None:
                continue
            row = self.db.execute(
                "SELECT charged + pending FROM token_balances WHERE workspace_key=? AND session_key=?",
                (self.project, key),
            ).fetchone()
            if (row[0] if row else 0) >= limit:
                raise TokenLimitExceeded(f"{_LABELS[scope]} Token 配额已用完")

    def reserve(
        self, messages: Sequence[Message], tools: Sequence[ToolDefinition]
    ) -> Callable[[TokenUsage], None]:
        amount = self.budget.input_size(messages, tools) + self.budget.output
        accounts = [
            ("session", self.session, self.limits.session),
            ("project", "", self.limits.project),
        ]
        enabled = [
            (scope, key, limit) for scope, key, limit in accounts if limit is not None
        ]
        with self.trace.span("budget.reserve", tokens=amount) as info:

            def check(scope: str, limit: int, used: int):
                if used + amount > limit:
                    info["blocked"] = scope
                    raise TokenLimitExceeded(
                        f"{_LABELS[scope]} Token 配额不足，需预留 {amount}，剩余 {max(0, limit - used)}"
                    )

            if self.limits.run is not None:
                check("run", self.limits.run, self.used)
            if enabled or self.save_usage:
                with new_transaction(self.db, write=True):
                    if self.save_usage:
                        self.save_usage(self.used + amount)
                    for scope, key, limit in enabled:
                        row = self.db.execute(
                            "SELECT charged + pending FROM token_balances WHERE workspace_key=? AND session_key=?",
                            (self.project, key),
                        ).fetchone()
                        check(scope, limit, row[0] if row else 0)
                        self.db.execute(
                            """INSERT INTO token_balances(workspace_key, session_key, charged, pending)
                               VALUES(?,?,0,?) ON CONFLICT(workspace_key,session_key)
                               DO UPDATE SET pending=pending+excluded.pending""",
                            (self.project, key, amount),
                        )
            self.used += amount

        def settle(usage: TokenUsage) -> None:
            actual = max(
                usage.input_tokens + usage.output_tokens, usage.total_tokens or 0
            )
            self.used += actual - amount
            if not enabled and not self.save_usage:
                return
            try:
                with new_transaction(self.db, write=True):
                    if self.save_usage:
                        self.save_usage(self.used)
                    self.db.executemany(
                        """UPDATE token_balances SET charged=charged+?, pending=pending-?
                           WHERE workspace_key=? AND session_key=?""",
                        ((actual, amount, self.project, key) for _, key, _ in enabled),
                    )
            except sqlite3.Error:
                logger.warning("用量结算失败，继续保留本次预留额度")

        return settle
