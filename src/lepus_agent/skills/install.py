"""Install one checked, disabled text skill without replacing existing material."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from lepus_agent.memory.store import write_transaction

from .loader import parse_skill
from .models import SkillDocument
from .sources import InstallRequest
from .store import SkillInfo, SkillRegistry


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


def _publish(
    registry: SkillRegistry, scope: str, doc: SkillDocument, rollback: ExitStack
) -> tuple[SkillInfo, bool]:
    ref = f"{scope}/{doc.name}"
    if existing := registry.matching_import(ref, doc.content_hash):
        return existing, False

    parent = registry.project_dir if scope == "project" else registry.global_dir
    staging = registry.home / "skills" / "staging"
    for root in (parent, staging):
        if root.resolve() != root:
            raise ValueError("安装目录不能使用符号链接")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = parent / doc.name
    with TemporaryDirectory(dir=staging) as tmp:
        pending = Path(tmp) / "SKILL.md"
        pending.write_bytes(doc.source.encode("utf-8"))
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise ValueError("安装目录已有同名内容，不能覆盖") from exc
        rollback.callback(folder.rmdir)
        target = folder / "SKILL.md"
        pending.rename(target)
        rollback.callback(target.unlink, missing_ok=True)
    item = registry.register(ref, origin="imported")
    if item.content_hash != doc.content_hash:
        raise ValueError("安装期间文件发生变化")
    return item, True


async def install_skill(
    registry: SkillRegistry, request: InstallRequest, *, turn_id: str | None = None
) -> InstallResult:
    """Keep network I/O outside the write lock. Publish the file and provenance together."""
    db = registry.db
    if db.in_transaction:
        raise ValueError("请在事务外安装技能")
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
        data, sha = await request.fetch(Path(registry.workspace), registry.home)
        with db:
            db.execute(
                "UPDATE skill_sources SET fetched_at=?,commit_sha=? WHERE id=?",
                (time(), sha, attempt),
            )
        source, subdir = request.read(data)
        doc = parse_skill(source)
        with db:
            db.execute(
                "UPDATE skill_sources SET checked_at=?,subdir=? WHERE id=?",
                (time(), subdir, attempt),
            )
        with ExitStack() as rollback:
            with write_transaction(db):
                item, created = _publish(registry, request.scope, doc, rollback)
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
            rollback.pop_all()
        return InstallResult(item, created, sha)
    except (Exception, asyncio.CancelledError) as exc:
        status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        with db:
            db.execute(
                "UPDATE skill_sources SET status=?,finished_at=? WHERE id=?",
                (status, time(), attempt),
            )
        raise
