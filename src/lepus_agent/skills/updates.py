"""Explicit upstream refreshes. A staged update never changes the live version."""

import json
import sqlite3
from dataclasses import dataclass
from difflib import SequenceMatcher
from time import time

from lepus_agent.storage.transaction import write_transaction

from . import preview
from .install import checked_source, finish
from .management import source_diff
from .models import text_hash
from .publication import publication
from .sources import InstallRequest, PackageFile, TextPackage
from .store import SkillInfo, SkillRegistry


def _merge(base: str, local: str, upstream: str) -> str | None:
    """Replay disjoint line edits only. Ambiguous or overlapping edits need review."""
    if local in (base, upstream):
        return upstream
    if upstream == base:
        return local
    lines = base.splitlines(keepends=True)
    edits = set()
    for text in (local, upstream):
        changed = text.splitlines(keepends=True)
        for tag, a, b, i, j in SequenceMatcher(None, lines, changed).get_opcodes():
            if tag == "equal":
                continue
            # Refuse edits whose original lines (or insertion anchors) are ambiguous.
            key = "".join(lines[a:b] if a != b else lines[max(0, a - 1) : a + 1])
            if not key or base.count(key) != 1:
                return None
            edits.add((a, b, "".join(changed[i:j])))
    result = []
    cursor = 0
    previous = -1
    for start, end, replacement in sorted(edits):
        if start < cursor or start == previous:
            return None
        result.extend(lines[cursor:start])
        result.append(replacement)
        cursor, previous = end, start
    return "".join(result + lines[cursor:])


def _imported(registry: SkillRegistry, ref: str) -> SkillInfo:
    item = registry.get(ref)
    if ref != item.ref or item.origin != "imported":
        raise ValueError("请明确指定已导入的 project/名称 或 global/名称")
    return item


def _upstream(
    registry: SkillRegistry, item: SkillInfo, revision: str | None
) -> tuple[InstallRequest, str, str | None]:
    cursor = registry.db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT s.workspace,s.kind,s.location,s.scope,s.revision,s.subdir,
                  p.source,p.content_hash,p.package_hash
           FROM skill_sources s JOIN skill_packages p ON p.source_id=s.id
           WHERE s.skill_id=? AND s.status='installed' AND s.version<=?
           ORDER BY s.version DESC LIMIT 1""",
        (item.id, item.version),
    ).fetchone()
    if row is None:
        raise ValueError("缺少原始安装来源，不能自动更新")
    if row["workspace"] != registry.workspace and row["kind"] != "github":
        raise ValueError("请在最初导入该本地文件的项目中更新")
    if text_hash(row["source"]) != row["content_hash"]:
        raise ValueError("原始技能包校验失败")
    request = InstallRequest(
        row["location"],
        row["scope"],
        row["revision"] if revision is None else revision,
        row["subdir"],
    )
    return request, row["source"], row["package_hash"]


async def stage_update(
    registry: SkillRegistry, ref: str, *, version: int, revision: str | None = None
) -> str:
    item = _imported(registry, ref)
    db = registry.db
    if type(version) is not int or version != item.version:
        raise ValueError("请核对当前技能版本")
    registry._check_file(item)
    if db.execute(
        "SELECT 1 FROM skill_pending WHERE skill_id=?", (item.id,)
    ).fetchone():
        raise ValueError("已有待发布更新，请先用 pending 查看并处理")
    request, base, package_hash = _upstream(registry, item, revision)
    current = registry.snapshot(item.id, version=version).document.source
    async with checked_source(registry, request) as checked:
        if checked.doc.name != item.name or checked.preview.script_dependent:
            raise ValueError("上游技能名称已变化或依赖脚本，不能更新")
        merged = _merge(base, current, checked.doc.source)
        if merged is not None and merged != checked.doc.source:
            doc, report = preview.inspect_package(
                request,
                checked.package.with_source(merged),
                checked.preview.commit_sha,
                db=db,
            )
            if doc.name != item.name or report.script_dependent:
                raise ValueError("本地覆盖后的技能名称已变化或依赖脚本，不能更新")
        with write_transaction(db):
            if registry.get(ref) != item:
                raise ValueError("检查期间技能状态已变化，请重新核对")
            registry._check_file(item)
            if checked.package.digest == package_hash or (
                package_hash is None and checked.doc.source == base
            ):
                finish(db, checked.attempt, item, created=False)
                return f"{ref} 上游内容未变化，保留 v{version}"
            checked.save(db)
            db.execute(
                """INSERT INTO skill_pending(source_id,skill_id,base_version,candidate,
                   candidate_hash,checker,policy) VALUES(?,?,?,?,?,?,?)""",
                (
                    checked.attempt,
                    item.id,
                    version,
                    merged,
                    text_hash(merged) if merged is not None else None,
                    preview.CHECKER_VERSION,
                    preview.POLICY_VERSION,
                ),
            )
            return pending_update(registry, ref)


@dataclass(frozen=True)
class _Pending:
    id: int
    version: int
    candidate: str | None
    checker: str
    policy: str
    request: InstallRequest
    package: TextPackage
    sha: str | None


def _pending_row(registry: SkillRegistry, item: SkillInfo) -> sqlite3.Row:
    cursor = registry.db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT u.source_id,u.base_version,u.candidate,u.candidate_hash,u.checker,u.policy,
                  s.location,s.scope,s.revision,s.subdir,s.commit_sha,p.source,p.manifest,
                  p.archive_hash,p.package_hash
           FROM skill_pending u JOIN skill_packages p USING(source_id)
           JOIN skill_sources s ON s.id=u.source_id
           WHERE u.skill_id=? AND s.status='pending' AND (s.workspace=? OR s.kind='github')""",
        (item.id, registry.workspace),
    ).fetchone()
    if row is None:
        raise ValueError("当前项目没有可处理的待发布更新")
    return row


def _pending(registry: SkillRegistry, item: SkillInfo) -> _Pending:
    row = _pending_row(registry, item)
    try:
        files = tuple(PackageFile(*f) for f in json.loads(row["manifest"]))
        package = TextPackage(row["source"], row["subdir"], files, row["archive_hash"])
        candidate = row["candidate"]
        if package.digest != row["package_hash"] or (
            candidate is not None and text_hash(candidate) != row["candidate_hash"]
        ):
            raise ValueError("哈希不匹配")
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"待发布更新 #{row['source_id']} 校验失败，请取消后重新检查"
        ) from exc
    return _Pending(
        row["source_id"],
        row["base_version"],
        candidate,
        row["checker"],
        row["policy"],
        InstallRequest(row["location"], row["scope"], row["revision"], row["subdir"]),
        package,
        row["commit_sha"],
    )


def pending_update(
    registry: SkillRegistry, ref: str, *, update_id: int | None = None
) -> str:
    item = _imported(registry, ref)
    pending = _pending(registry, item)
    if update_id is not None and pending.id != update_id:
        raise ValueError("请核对更新编号")
    base = registry.snapshot(item.id, version=pending.version).document.source
    effective = pending.candidate or pending.package.source
    _, report = preview.inspect_package(
        pending.request,
        pending.package.with_source(effective),
        pending.sha,
        db=registry.db,
    )
    lines = [f"{ref} · 更新 #{pending.id} · 基于 v{pending.version}"]
    if effective != pending.package.source:
        lines.append(
            f"已重放本地覆盖 · 上游 SHA-256   {text_hash(pending.package.source)}"
        )
    lines.append(report.describe())
    if pending.candidate is None:
        lines.append(
            "本地修改与上游冲突，禁止发布。请核对下方差异，取消后手动整理并扫描。"
        )
    elif pending.version != item.version or (pending.checker, pending.policy) != (
        preview.CHECKER_VERSION,
        preview.POLICY_VERSION,
    ):
        lines.append("基础版本或检查策略已变化，请取消并重新检查。")
    else:
        lines.append(
            f"确认发布为停用版本   apply {ref} {pending.id} --version {pending.version}"
        )
    lines.append(f"取消更新   discard {ref} {pending.id}")
    lines.append(
        source_diff(
            base,
            effective,
            f"{ref} v{pending.version}",
            "待发布" if pending.candidate else "上游原文",
        )
    )
    return "\n".join(lines)


def apply_update(
    registry: SkillRegistry, ref: str, update_id: int, *, version: int
) -> SkillInfo:
    item = _imported(registry, ref)
    pending = _pending(registry, item)
    if (
        type(update_id) is not int
        or pending.id != update_id
        or type(version) is not int
        or pending.version != version
        or item.version != version
    ):
        raise ValueError("请核对更新编号及当前技能版本")
    if pending.candidate is None:
        raise ValueError("本地修改与上游冲突，不能发布")
    if (pending.checker, pending.policy) != (
        preview.CHECKER_VERSION,
        preview.POLICY_VERSION,
    ):
        raise ValueError("检查策略已变化，请取消更新并重新检查")
    db = registry.db
    doc, report = preview.inspect_package(
        pending.request,
        pending.package.with_source(pending.candidate),
        pending.sha,
        db=db,
    )
    if doc.name != item.name or report.script_dependent:
        raise ValueError("待发布内容不符合文本技能要求")
    with publication(registry, pending.request.scope, doc, current=item):
        if _pending(registry, item) != pending:
            raise ValueError("待发布更新已变化")
        result = registry._save(pending.request.scope, doc, "imported", upstream=True)
        finish(db, pending.id, result, created=True)
        db.execute("DELETE FROM skill_pending WHERE source_id=?", (pending.id,))
        return result


def discard_update(registry: SkillRegistry, ref: str, update_id: int) -> None:
    with write_transaction(registry.db):
        item = _imported(registry, ref)
        # A damaged candidate must still be discardable without parsing its contents.
        row = _pending_row(registry, item)
        if type(update_id) is not int or row["source_id"] != update_id:
            raise ValueError("请核对更新编号")
        db = registry.db
        db.execute("DELETE FROM skill_pending WHERE source_id=?", (update_id,))
        db.execute("DELETE FROM skill_packages WHERE source_id=?", (update_id,))
        db.execute(
            "UPDATE skill_sources SET status='cancelled',finished_at=? WHERE id=?",
            (time(), update_id),
        )
