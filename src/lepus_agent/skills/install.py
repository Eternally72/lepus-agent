"""Install one checked, disabled text skill without replacing existing material."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time

from .models import SkillDocument
from .preview import ReviewInstall, SkillPreview, inspect_package
from .publication import publication
from .sources import InstallRequest, TextPackage
from .store import SkillInfo, SkillRegistry


class InstallDeclined(ValueError):
    """The user declined the checked snapshot before publication."""


@dataclass(frozen=True)
class InstallResult:
    item: SkillInfo
    created: bool
    commit_sha: str | None

    def describe(self) -> str:
        state = "已启用" if self.item.enabled else "未启用"
        action = "已安装" if self.created else "内容相同，保留原版本"
        revision = f" · {self.commit_sha}" if self.commit_sha else ""
        return (
            f"{action} {self.item.ref} v{self.item.version}（{state}）{revision}\n"
            "仅支持 SKILL.md 文本，未安装或执行随附脚本和资源。"
        )


@dataclass(frozen=True)
class CheckedPackage:
    attempt: int
    package: TextPackage
    doc: SkillDocument
    preview: SkillPreview

    def save(self, db: sqlite3.Connection) -> None:
        db.execute(
            """INSERT INTO skill_packages(source_id,source,content_hash,manifest,archive_hash,package_hash)
               VALUES(?,?,?,?,?,?)""",
            (
                self.attempt,
                self.doc.source,
                self.doc.content_hash,
                self.package.manifest,
                self.package.archive_hash,
                self.package.digest,
            ),
        )


def finish(
    db: sqlite3.Connection, attempt: int, item: SkillInfo, *, created: bool
) -> None:
    db.execute(
        """UPDATE skill_sources SET status=?,skill_id=?,version=?,finished_at=? WHERE id=?""",
        (
            "installed" if created else "unchanged",
            item.id,
            item.version,
            time(),
            attempt,
        ),
    )


@asynccontextmanager
async def checked_source(
    registry: SkillRegistry, request: InstallRequest, *, turn_id: str | None = None
) -> AsyncIterator[CheckedPackage]:
    """Keep network I/O and any review outside the write transaction."""
    db = registry.db
    if db.in_transaction:
        raise ValueError("请在事务外安装或更新技能")
    with db:
        attempt = db.execute(
            """INSERT INTO skill_sources(workspace,turn_id,scope,kind,location,revision,subdir,started_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                registry.workspace,
                turn_id,
                request.scope,
                request.kind,
                request.source,
                request.ref,
                request.subdir,
                time(),
            ),
        ).lastrowid
    try:
        workspace = Path(registry.workspace)
        data, sha = await request.fetch(workspace, registry.home)
        with db:
            db.execute(
                "UPDATE skill_sources SET fetched_at=?,commit_sha=? WHERE id=?",
                (time(), sha, attempt),
            )
        package = request.read(data, workspace, registry.home)
        del data
        doc, preview = inspect_package(request, package, sha, db=db)
        with db:
            db.execute(
                "UPDATE skill_sources SET checked_at=?,subdir=? WHERE id=?",
                (time(), preview.subdir, attempt),
            )
        yield CheckedPackage(attempt, package, doc, preview)
    except (Exception, asyncio.CancelledError) as exc:
        status = (
            "cancelled"
            if isinstance(exc, (asyncio.CancelledError, InstallDeclined))
            else "failed"
        )
        with db:
            db.execute(
                "UPDATE skill_sources SET status=?,finished_at=? WHERE id=? AND status='pending'",
                (status, time(), attempt),
            )
        raise


async def install_skill(
    registry: SkillRegistry,
    request: InstallRequest,
    *,
    turn_id: str | None = None,
    review: ReviewInstall | None = None,
) -> InstallResult:
    async with checked_source(registry, request, turn_id=turn_id) as checked:
        preview = checked.preview
        approved = review is None or await review(preview)
        if preview.script_dependent:
            raise ValueError("技能依赖脚本，当前仅支持纯文本，未安装")
        if approved is not True:
            raise InstallDeclined("已取消技能安装")
        with publication(
            registry, request.scope, checked.doc, installation=checked.attempt
        ) as existing:
            item = existing or registry.register(
                f"{request.scope}/{checked.doc.name}", origin="imported"
            )
            if existing is None:
                checked.save(registry.db)
            finish(registry.db, checked.attempt, item, created=existing is None)
        return InstallResult(item, existing is None, preview.commit_sha)
