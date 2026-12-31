"""Re-use an opt-in task journal to await an interactive tool decision."""

import json
import sqlite3
from hashlib import sha256
from pathlib import Path

from lepus_agent.tools import Permission, ToolCall, ToolPolicy

_BUILTIN = {"read_file", "echo"}
_READERS = _BUILTIN | {
    "current_time",
    "list_files",
    "search_text",
    "search_files",
    "git_status",
    "git_diff",
}
_REVIEW = {"web_fetch", "web_search", "workflow_run"}


class ReviewRequired(ValueError):
    """Raised before any external effect or long-lived approval wait."""


async def _pause(call: ToolCall) -> bool:
    if call.name not in _REVIEW:
        return False
    raise ReviewRequired("请从 /inbox 恢复任务并核对操作")


def _search_key(policy: ToolPolicy) -> str:
    return sha256((policy.search_url or "").encode()).hexdigest()


def _readers(policy: ToolPolicy) -> set[str]:
    readers = {
        name
        for name in _READERS
        if policy.overrides.get(
            name, Permission.ALLOW if name in _BUILTIN else Permission.DENY
        )
        == Permission.ALLOW
    }
    if "read_file" not in readers:
        readers -= {"search_text", "git_diff"}
    return readers


def _reviewable(policy: ToolPolicy) -> set[str]:
    return {
        name
        for name in _REVIEW
        if policy.optional_permission(name) in (Permission.ALLOW, Permission.ASK)
    }


def ceiling(policy: ToolPolicy) -> str:
    """No prompt, arguments, URLs, credentials or approval result enter this record."""
    return json.dumps(
        {
            "tools": sorted(_readers(policy) | _reviewable(policy)),
            "search": _search_key(policy),
        }
    )


def review_policy(
    db: sqlite3.Connection,
    workspace: Path,
    session_id: str,
    policy: ToolPolicy | None,
    *,
    resumed_turn: str | None,
) -> ToolPolicy | None:
    row = db.execute(
        """SELECT r.review_access, (SELECT turn_id FROM run_events e
            WHERE e.session_id=r.session_id AND kind='turn.started' ORDER BY id LIMIT 1)
            FROM schedule_runs r JOIN schedules s ON s.number=r.schedule_number
            WHERE s.workspace=? AND r.session_id=? AND r.review_access IS NOT NULL""",
        (str(workspace), session_id),
    ).fetchone()
    if not row or row[1] != resumed_turn:
        return None
    policy = policy or ToolPolicy()
    if resumed_turn is not None and policy.confirm is None:
        raise ValueError("请在交互终端恢复需要审批的计划任务")
    cap = json.loads(row[0])
    names = set(cap["tools"])
    readers = _readers(policy) & names
    allowed = _reviewable(policy) & names
    if _search_key(policy) != cap["search"]:
        allowed.discard("web_search")
    overrides = {
        name: Permission.ALLOW if name in readers else Permission.DENY
        for name in _READERS
    }
    overrides.update(
        {
            name: Permission.ASK if name in allowed else Permission.DENY
            for name in _REVIEW
        }
    )
    return ToolPolicy(
        overrides,
        confirm=policy.confirm if resumed_turn else _pause,
        search_url=policy.search_url,
    )
