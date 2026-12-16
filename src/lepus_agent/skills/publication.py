"""Bridge a short SQLite publication and a single managed file replacement."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from filelock import FileLock, Timeout

from lepus_agent.memory.store import write_transaction

from .frontmatter import validate_name
from .models import SkillDocument, text_hash

if TYPE_CHECKING:
    from .store import SkillInfo, SkillRegistry

logger = logging.getLogger(__name__)


@contextmanager
def _lock(home: Path) -> Iterator[None]:
    # Cover the gap between the durable intent and the publishing transaction.
    locks = home / "locks"
    path = locks / "skill-publication.lock"
    if path.resolve() != path:
        raise ValueError("技能发布锁不能使用链接")
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with FileLock(path, timeout=3):
            yield
    except Timeout as exc:
        raise ValueError("技能正在发布，请稍后重试") from exc


def _recover(registry: SkillRegistry) -> None:
    """Called under the profile lock. Never replace an unrelated disk edit."""
    db = registry.db
    with write_transaction(db):
        rows = db.execute(
            """SELECT workspace,name,token,skill_id,version,new_hash,installation
               FROM skill_publications WHERE workspace IN ('',?)""",
            (registry.workspace,),
        ).fetchall()
        for workspace, name, token, skill_id, version, digest, installation in rows:
            validate_name(name)
            if UUID(token).hex != token:
                raise ValueError("无效的技能发布记录")
            directory = registry._dirs["project" if workspace else "global"]
            folder = directory.path / name
            try:
                if folder.resolve() != folder or (
                    folder.exists() and not folder.is_dir()
                ):
                    raise ValueError("恢复目录已变化")
                (folder / f".pending-{token}").unlink(missing_ok=True)
                actual = text_hash(directory.read(name))
            except FileNotFoundError:
                actual = None
            except ValueError:
                actual = "conflict"
            if skill_id is None:
                # This folder was absent before publication. Never remove sidecars.
                registered = db.execute(
                    "SELECT 1 FROM skills WHERE workspace=? AND name=?",
                    (workspace, name),
                ).fetchone()
                if registered:
                    actual = "conflict"
                elif actual == digest:
                    (folder / "SKILL.md").unlink()
                    actual = None
                if actual is None and folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
                if installation is not None:
                    db.execute(
                        "UPDATE skill_sources SET status='failed',finished_at=? WHERE id=? AND status='pending'",
                        (time(), installation),
                    )
                conflict = actual is not None
            else:
                item = registry.get(skill_id)
                if (
                    item.workspace != workspace
                    or item.name != name
                    or item.version != version
                ):
                    actual = "conflict"
                elif actual == digest and actual != item.content_hash:
                    original = registry.snapshot(skill_id, version=version).document
                    directory.write(name, original.source, expected=digest, token=token)
                conflict = actual not in (item.content_hash, digest)
            if conflict:
                logger.warning("保留未登记的技能文件 %s，请检查后重新扫描", name)
            db.execute("DELETE FROM skill_publications WHERE token=?", (token,))


def recover(registry: SkillRegistry) -> None:
    db = registry.db
    if db.in_transaction or db.execute("PRAGMA user_version").fetchone()[0] < 11:
        return
    if db.execute(
        "SELECT 1 FROM skill_publications WHERE workspace IN ('',?) LIMIT 1",
        (registry.workspace,),
    ).fetchone():
        with _lock(registry.home):
            _recover(registry)


@contextmanager
def publication(
    registry: SkillRegistry,
    scope: str,
    doc: SkillDocument,
    *,
    current: SkillInfo | None = None,
    installation: int | None = None,
    create: bool = False,
) -> Iterator[SkillInfo | None]:
    """Journal only the filesystem boundary. No fetching or approval under lock."""
    db = registry.db
    if (
        db.in_transaction
        or sum((current is not None, installation is not None, create)) != 1
    ):
        raise ValueError("请在事务外发布指定技能")
    workspace = registry.workspace if scope == "project" else ""
    ref = f"{scope}/{doc.name}"
    directory = registry._dirs[scope]
    folder = directory.path / doc.name
    token = uuid4().hex
    with _lock(registry.home):
        with write_transaction(db):
            if current is None:
                if installation is not None:
                    existing = registry.matching_import(ref, doc.content_hash)
                    if existing:
                        yield existing
                        return
                elif db.execute(
                    "SELECT 1 FROM skills WHERE workspace=? AND name=?",
                    (workspace, doc.name),
                ).fetchone():
                    raise ValueError("同名技能已存在，不能覆盖")
                if folder.resolve() != folder or folder.exists():
                    raise ValueError("安装目录已有同名内容或链接，不能覆盖")
            else:
                if current.origin == "bundled" or registry.get(ref) != current:
                    raise ValueError("技能状态已变化或随附技能只读")
                registry._check_file(current)
            db.execute(
                """INSERT INTO skill_publications(workspace,name,token,skill_id,version,new_hash,installation)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    workspace,
                    doc.name,
                    token,
                    current.id if current else None,
                    current.version if current else None,
                    doc.content_hash,
                    installation,
                ),
            )
        created_folder = False
        try:
            with write_transaction(db):
                if installation is not None:
                    folder.mkdir(mode=0o700, parents=True)
                    created_folder = True
                    directory.write(doc.name, doc.source, expected=None, token=token)
                elif current is not None and registry.get(ref) != current:
                    raise ValueError("技能状态已变化，请刷新")
                yield None
                if create:
                    folder.mkdir(mode=0o700, parents=True)
                    created_folder = True
                    directory.write(doc.name, doc.source, expected=None, token=token)
                elif current:
                    directory.write(
                        doc.name, doc.source, expected=current.content_hash, token=token
                    )
                result = registry.get(ref)
                if result.content_hash != doc.content_hash:
                    raise ValueError("发布期间文件发生变化")
                registry._check_file(result)
                db.execute("DELETE FROM skill_publications WHERE token=?", (token,))
        except BaseException:
            if current is None and not created_folder:
                # A concurrent creator owns any new folder, even if its contents
                # happen to match the candidate we were about to write.
                with write_transaction(db):
                    db.execute("DELETE FROM skill_publications WHERE token=?", (token,))
            else:
                _recover(registry)
            raise
