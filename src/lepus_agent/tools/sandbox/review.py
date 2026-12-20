"""One pending patch per project. Only the local reviewer can write to the host."""

import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import write_transaction

from .patch import Change, validate
from .snapshot import Source

_SELECT = "SELECT revision,payload FROM sandbox_changes WHERE workspace=? AND slot=?"


def stage(
    root: Path, home: Path, sources: dict[str, Source], changes: dict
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
        if db.execute(_SELECT, (str(root), "pending")).fetchone():
            raise ValueError("已有待审变更，请先用 /sandbox diff 查看并处理")
        db.execute(
            "INSERT INTO sandbox_changes VALUES (?, 'pending', ?, ?)",
            (str(root), uuid4().hex, payload),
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
    if action not in {"diff", "apply", "undo", "discard"}:
        raise ValueError("请使用 /sandbox diff、apply、undo 或 discard")
    key = (str(root), "undo" if action == "undo" else "pending")
    empty = "没有可撤回的沙箱变更" if action == "undo" else "没有待审的沙箱变更"
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sandbox_changes'"
            ).fetchone()
        ):
            return empty
        row = db.execute(_SELECT, key).fetchone()
    if row is None:
        return empty
    patch = [Change(**entry) for entry in json.loads(row[1])]
    if action == "undo":
        patch = [item.inverse() for item in patch]
    validate(root, home, patch)
    preview = "\n\n".join(item.preview() for item in patch)
    if action == "diff":
        return preview
    if confirm is None or await confirm(preview) is not True:
        return "已取消，工作区未修改"
    if sys.platform != "linux":
        raise ValueError("只支持在 Linux 上写回沙箱变更")
    written = []
    try:
        with open_state(home) as db, write_transaction(db):
            if db.execute(_SELECT, key).fetchone() != row:
                raise ValueError("待审版本已变化，请重新预览")
            db.execute("DELETE FROM sandbox_changes WHERE workspace=? AND slot=?", key)
            if action == "discard":
                return "已放弃待审变更，工作区未修改"
            for item in patch:
                item.check_current(root, home)
            for item in patch:
                item.write(root, home)
                written.append(item)
            if action == "apply":
                db.execute(
                    "INSERT OR REPLACE INTO sandbox_changes VALUES (?, 'undo', ?, ?)",
                    (str(root), *row),
                )
    except BaseException:
        # Compensation also covers a failed SQLite commit after the file replacements.
        failed = []
        for item in reversed(written):
            try:
                item.inverse().write(root, home)
            except ValueError, OSError:
                failed.append(item.name)
        if failed:
            raise ValueError(
                "以下文件无法自动恢复，请手动核对：" + "、".join(failed)
            ) from None
        raise
    return f"已{'写回' if action == 'apply' else '撤回'} {len(patch)} 个文件的变更"
