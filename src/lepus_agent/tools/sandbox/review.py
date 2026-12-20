"""One pending patch per project. Only the local reviewer can write to the host."""

import json
import sqlite3
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from lepus_agent.observability.scope import scope_key
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.locks import exclusive_lock
from lepus_agent.storage.transaction import new_transaction, write_transaction

from . import journal
from .patch import Change, validate
from .snapshot import Source


def stage(
    root: Path,
    home: Path,
    sources: dict[str, Source],
    changes: dict,
    event_id: int | None,
) -> tuple[str, ...]:
    from lepus_agent.application.migrations import open_state

    patch = []
    for name, text in sorted(changes.items()):
        source = sources.get(name)
        patch.append(
            Change(
                name,
                source.text if source else None,
                text,
                source.mode if source else 0o600,
            )
        )
    validate(root, home, patch)
    for item in patch:
        item.check_current(root, home)
    payload = json.dumps([asdict(item) for item in patch], ensure_ascii=False)
    with open_state(home) as db, write_transaction(db):
        if journal.intent(db, str(root)):
            raise ValueError(journal.BLOCKED)
        if journal.proposal(db, str(root), "apply"):
            raise ValueError("已有待审变更，请先用 /sandbox diff 查看并处理")
        revision = uuid4().hex
        db.execute(
            "INSERT INTO sandbox_changes VALUES (?, 'pending', ?, ?)",
            (str(root), revision, payload),
        )
        db.execute(
            """INSERT INTO sandbox_receipts(revision,workspace,state,event_id)
               VALUES(?,?,'pending',?)""",
            (revision, str(root), event_id),
        )
    return tuple(item.name for item in patch)


async def review_sandbox(
    action: str,
    *,
    workspace: Path,
    home: Path,
    confirm: Callable[[str], Awaitable[bool]] | None = None,
) -> str:
    """Review a fixed snapshot, releasing the database before asking for a decision."""
    from lepus_agent.application.migrations import open_state, validate_home

    root = workspace.resolve(strict=True)
    validate_home(home)
    home = home.resolve()
    if action not in {"diff", "apply", "undo", "discard", "check", "reconcile"}:
        raise ValueError(
            "请使用 /sandbox diff、apply、undo、discard、check 或 reconcile"
        )
    project = str(root)
    checking = action in {"check", "reconcile"}
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sandbox_changes'"
            ).fetchone()
        ):
            return _empty(action)
        with new_transaction(db, write=False):
            mark = journal.intent(db, project)
            if checking and not mark:
                return _empty(action)
            if mark and not checking and action != "diff":
                raise ValueError(journal.BLOCKED)
            operation = mark.operation if checking else action
            row = journal.proposal(db, project, operation)
    if mark and checking and (not row or mark.revision != row[0]):
        raise ValueError("找不到匹配的沙箱快照，请手动核对工作区")
    if not row:
        return _empty(action)
    patch = [Change(**entry) for entry in json.loads(row[1])]
    if operation == "undo":
        patch = [item.inverse() for item in patch]
    validate(root, home, patch)
    preview = "\n\n".join(item.preview() for item in patch)
    if action == "diff":
        return preview
    if checking:
        states = journal.inspect(root, home, patch)
        title = "写回" if operation == "apply" else "撤回"
        summary = "\n".join(
            f"{state}  {item.name}" for state, item in zip(states, patch, strict=True)
        )
        preview = f"待核对的{title}\n{summary}\n\n{preview}"
        if len(set(states)) != 1 or "无法确认" in states:
            message = "文件仅部分完成或另有改动。请手动核对，统一还原到原状态或目标状态，再用 /sandbox check 检查。"
            if action == "check":
                return f"{message}\n{preview}"
            raise ValueError(message)
        if action == "check":
            return f"{preview}\n\n使用 /sandbox reconcile 确认结果，仅更新本地记录。"
    if confirm is None or await confirm(preview) is not True:
        return "已取消，工作区未修改"
    if sys.platform != "linux":
        raise ValueError("只支持在 Linux 上写回沙箱变更")

    # No lock or transaction spans the review dialog. The project lock also
    # prevents a concurrent reviewer from resolving an active writer's intent.
    with (
        exclusive_lock(
            home, "sandbox-" + scope_key(project), busy="沙箱正在写入，请稍后核对"
        ),
        open_state(home) as db,
    ):
        if checking:
            if journal.inspect(root, home, patch) != states:
                raise ValueError("核对期间工作区已变化，请重新检查")
            applied = states[0] == "目标状态"
            journal.finish(db, project, operation, row, mark, applied=applied)
            return (
                "已确认操作完成，未重复写入文件"
                if applied
                else "已确认文件仍在原状态，未重放操作"
            )
        if action == "discard":
            journal.finish(db, project, action, row, None)
            return "已放弃待审变更，工作区未修改"
        _write(db, root, home, action, row, patch)
    return f"已{'写回' if action == 'apply' else '撤回'} {len(patch)} 个文件的变更"


def _empty(action: str) -> str:
    if action in {"check", "reconcile"}:
        return "没有待核对的沙箱写入"
    return "没有可撤回的沙箱变更" if action == "undo" else "没有待审的沙箱变更"


def _write(
    db: sqlite3.Connection,
    root: Path,
    home: Path,
    action: str,
    row: tuple[str, str],
    patch: list[Change],
) -> None:
    project = str(root)
    for item in patch:
        item.check_current(root, home)
    mark = journal.begin(db, project, action, row)
    written = []
    try:
        for item in patch:
            item.write(root, home)
            written.append(item)
        journal.finish(db, project, action, row, mark)
    except BaseException:
        for item in reversed(written):
            try:
                item.inverse().write(root, home)
            except ValueError, OSError:
                pass
        # Clear the intent only if every file really is back at its original state.
        if set(journal.inspect(root, home, patch)) != {"原状态"}:
            raise ValueError("未能确认所有文件已恢复，请使用 /sandbox check") from None
        journal.finish(db, project, action, row, mark, applied=False)
        raise
