"""A text watch stores a digest, not a shadow copy of the document."""

import os
import sqlite3
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from lepus_agent.tools import Permission, ToolPolicy
from lepus_agent.tools.files import visible
from lepus_agent.tools.read_file import MAX_FILE_BYTES, FileSnapshot
from lepus_agent.workspace import open_regular_file


@dataclass(frozen=True)
class WatchedFile:
    snapshot: FileSnapshot
    root: str
    digest: str


def inspect_file(
    path: str,
    workspace: Path,
    home: Path,
    policy: ToolPolicy | None,
    *,
    expected_root: str | None = None,
) -> WatchedFile:
    root = workspace.resolve()
    if policy and (
        policy.file_scope
        or policy.overrides.get("read_file", Permission.ALLOW) != Permission.ALLOW
    ):
        raise ValueError("监控文件需要已允许的只读权限")
    if (
        not isinstance(path, str)
        or not path.strip()
        or not path.isprintable()
        or len(path) > 1024
    ):
        raise ValueError("请指定一个可见的项目文件")
    relative = Path(path)
    if not visible(root, home.resolve(), relative):
        raise ValueError("不能监控隐藏文件、凭据或项目外的文件")
    try:
        identity = root.stat()
        prefix = f"{identity.st_dev}/{identity.st_ino}"
        if expected_root is not None and prefix != expected_root:
            raise ValueError("项目目录已更换，请重新建立监控")
        with open_regular_file(root, relative) as source:
            if not os.path.samestat(identity, root.stat()):
                raise ValueError("项目目录已更换")
            before = os.fstat(source.fileno())
            if before.st_nlink != 1:
                raise ValueError("监控文件不能使用硬链接")
            data = source.read(MAX_FILE_BYTES + 1)
            after = os.fstat(source.fileno())
            if (
                not os.path.samestat(identity, root.stat())
                or after.st_nlink != 1
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_size != after.st_size
            ):
                raise ValueError("读取时文件有更改，请稍后重试")
        if len(data) > MAX_FILE_BYTES or b"\0" in data:
            raise ValueError("需要 2 MiB 以内的 UTF-8 文本")
        data.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError("无法安全读取项目内的 UTF-8 文本文件") from exc
    return WatchedFile(
        FileSnapshot(str(relative), data),
        prefix,
        sha256(data).hexdigest(),
    )


@dataclass(frozen=True)
class Change:
    state: str
    current: WatchedFile | None = None


def inspect_change(
    db: sqlite3.Connection, number: int, workspace: Path, home: Path, policy: ToolPolicy
) -> Change:
    """No transaction is held during file I/O. The claim rechecks the live plan."""
    row = db.execute(
        """SELECT f.path,f.root,f.digest FROM schedule_files f JOIN schedules s USING(number)
            WHERE number=? AND s.workspace=? AND s.status='active'""",
        (number, str(workspace)),
    ).fetchone()
    if row:
        path, root, digest = row
        try:
            current = inspect_file(path, workspace, home, policy, expected_root=root)
        except ValueError:
            return Change("inaccessible")
        return Change("unchanged" if digest == current.digest else "changed", current)
    return Change("inaccessible")


def acknowledge(db: sqlite3.Connection, session: str, success: bool) -> bool:
    """Advance the digest only for an acknowledged analysis of this exact version."""
    return bool(
        db.execute(
            """UPDATE schedule_files SET digest=CASE WHEN ? THEN pending ELSE digest END,
           pending=NULL,pending_session=NULL WHERE pending_session=?""",
            (success, session),
        ).rowcount
    )
