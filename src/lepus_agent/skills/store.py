"""Scoped skill registration. Only an explicitly enabled snapshot enters FTS."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, Literal

from lepus_agent.shared.lexical import normalize, terms
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import write_transaction

from .discovery import directories
from .frontmatter import validate_name
from .loader import parse_skill
from .models import SkillDocument, text_hash
from .publication import publication, recover
from .versions import RuleRevision, SkillVersion, revisions

if TYPE_CHECKING:
    from .edits import Edit

type Origin = Literal["user", "bundled", "imported", "learned"]
_OWNERS = {
    "user": "user",
    "bundled": "system",
    "imported": "external",
    "learned": "agent",
}
_INFO = """SELECT s.id,s.workspace,s.name,s.origin,s.owner,s.version,s.status,s.enabled,
    v.content_hash,v.description,v.aliases,v.categories,s.local_aliases,{flags},{revocations},{held}{extra}
    FROM skills s JOIN skill_versions v ON v.skill_id=s.id AND v.version=s.version
    WHERE s.workspace IN ('',?)"""


@dataclass(frozen=True)
class SkillInfo:
    id: int
    workspace: str
    name: str
    origin: Origin
    owner: str
    version: int
    status: str
    enabled: bool
    content_hash: str
    description: str
    aliases: tuple[str, ...]
    categories: tuple[str, ...]
    local_aliases: tuple[str, ...]
    pinned: bool = False
    importance: float | None = None
    archived: bool = False
    revocations: int = 0
    held: bool = False

    @property
    def ref(self) -> str:
        return ("project/" if self.workspace else "global/") + self.name


@dataclass(frozen=True)
class ScanIssue:
    ref: str
    reason: str


def _labels(doc: SkillDocument, *keys: str) -> tuple[str, ...]:
    labels = {}
    for fields in (doc.frontmatter, doc.frontmatter.get("metadata", {})):
        for key in keys:
            values = fields.get(key, [])
            for label in values if isinstance(values, list) else [values]:
                if isinstance(label, str) and label.strip():
                    labels[label.strip()] = None
    return tuple(labels)


def _qualified(ref: str) -> tuple[str, str]:
    if not isinstance(ref, str) or "/" not in ref:
        raise ValueError("请使用 project/名称 或 global/名称")
    scope, _, name = ref.partition("/")
    if scope not in ("project", "global"):
        raise ValueError("请使用 project/名称 或 global/名称")
    validate_name(name)
    return scope, name


def _hold_expression(version: int) -> str:
    if version < 77:
        return "0"
    return "(s.id,s.version) IN (SELECT skill_id,version FROM learning_held_versions)"


def list_references(home: Path, workspace: Path) -> list[tuple[str, int, bool, bool]]:
    """Read only names and state for the picker, without recovery or file access."""
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skills'"
            ).fetchone()
        ):
            return []
        rows = db.execute(
            f"""SELECT workspace, name, version, enabled, {_hold_expression(schema_version(db))}
               FROM skills s WHERE workspace IN ('', ?) ORDER BY name, workspace DESC""",
            (str(workspace.resolve()),),
        )
        refs = []
        for project, name, version, enabled, held in rows:
            validate_name(name)
            scope = "project" if project else "global"
            refs.append((f"{scope}/{name}", version, bool(enabled), bool(held)))
        return refs


class SkillRegistry:
    def __init__(self, db: sqlite3.Connection, home: Path, workspace: Path):
        self.db = db
        self.home = home.absolute()
        self.workspace = str(workspace.resolve())
        self._dirs = directories(home, self.workspace)
        self.project_dir = self._dirs["project"].path
        self.global_dir = self._dirs["global"].path
        version = schema_version(db)
        self.hold_expression = _hold_expression(version)
        columns = {
            "held": self.hold_expression,
            "flags": "s.pinned,s.importance,s.archived"
            if version >= 23
            else "0,NULL,0",
            "revocations": "s.revocations" if version >= 26 else "0",
        }
        self._info = _INFO.format(**columns, extra="")
        self._versions = _INFO.format(
            **columns,
            extra=",v.parent_version,v.author,v.reason,v.created_at,v.source,v.content_hash,v.rule_map",
        )
        recover(self)

    def _entries(self, where: str, *args) -> list[SkillInfo]:
        rows = self.db.execute(self._info + where, (self.workspace, *args))
        return [self._item(row) for row in rows]

    @staticmethod
    def _item(row: tuple) -> SkillInfo:
        return SkillInfo(
            *row[:7],
            bool(row[7]),
            *row[8:10],
            tuple(json.loads(row[10])),
            tuple(json.loads(row[11])),
            tuple(json.loads(row[12])),
            bool(row[13]),
            row[14],
            bool(row[15]),
            row[16],
            bool(row[17]),
        )

    def review_snapshots(
        self, relevant: Callable[[int, str], bool]
    ) -> Iterator[tuple[SkillInfo, SkillVersion]]:
        """Read the current library in one query, including disabled reuse leads."""
        rows = self.db.execute(
            self._versions + " ORDER BY s.name,s.workspace", (self.workspace,)
        )
        for row in rows:
            if (
                row[15]
                or row[17]
                or (row[6] == "invalid" and self.withdrawn(skill_id=row[0]))
            ):
                continue
            source = row[-3]
            if text_hash(source) != row[8]:
                raise ValueError("技能快照校验失败")
            if relevant(row[0], source):
                item = self._item(row)
                yield item, self._decode_snapshot(item, item.version, row[-7:])

    def list(self, *, include_disabled: bool = False) -> list[SkillInfo]:
        where = (
            ""
            if include_disabled
            else f" AND s.enabled=1 AND NOT {self.hold_expression}"
        )
        return self._entries(where + " ORDER BY s.name,s.workspace")

    def lessons(self) -> Iterator[tuple[SkillInfo, str]]:
        """Read a bounded set of enabled, local procedures without touching files."""
        rows = self.db.execute(
            self._versions
            + f""" AND s.workspace=? AND s.origin='learned' AND s.status='ready' AND NOT {self.hold_expression}
                  AND s.enabled=1 AND v.categories!='[]' AND length(v.source)<=8192
                  ORDER BY v.created_at DESC,s.id DESC LIMIT 64""",
            (self.workspace, self.workspace),
        )
        for row in rows:
            item = self._item(row)
            source = row[-3]
            if item.categories and text_hash(source) == item.content_hash:
                yield item, source

    def feedback_sources(self, ref: str | int) -> tuple[int, ...]:
        """Return only local task numbers behind the current revision's hold."""
        item = self.get(ref)
        if not item.held:
            return ()
        return tuple(
            number
            for (number,) in self.db.execute(
                """SELECT DISTINCT t.number FROM learning_skill_sources i
                JOIN learning_rejected_turns t USING(turn_id)
                WHERE i.skill_id=? AND i.version=? AND t.workspace=? ORDER BY t.number""",
                (item.id, item.version, self.workspace),
            )
        )

    def version_held(self, skill_id: int, version: int) -> bool:
        return bool(
            schema_version(self.db) >= 77
            and self.db.execute(
                "SELECT 1 FROM learning_held_versions WHERE skill_id=? AND version=? LIMIT 1",
                (skill_id, version),
            ).fetchone()
        )

    def withdrawn(
        self, *, skill_id: int | None = None, draft_id: int | None = None
    ) -> bool:
        if schema_version(self.db) < 18:
            return False
        return (
            self.db.execute(
                """SELECT 1 FROM skill_withdrawals WHERE draft_id=?
               UNION ALL SELECT 1 FROM skill_withdrawn_versions w JOIN skills s
                 ON s.id=w.skill_id AND s.version=w.version WHERE s.id=? LIMIT 1""",
                (draft_id, skill_id),
            ).fetchone()
            is not None
        )

    def get(self, ref: str | int) -> SkillInfo:
        """Management lookup includes disabled entries, always scoped to this workspace."""
        if type(ref) is int:
            if not 0 < ref < 2**63:
                raise ValueError("无效的技能 ID")
            matches = self._entries(" AND s.id=?", ref)
        elif isinstance(ref, str) and "/" in ref:
            scope, name = _qualified(ref)
            workspace = self.workspace if scope == "project" else ""
            matches = self._entries(" AND s.workspace=? AND s.name=?", workspace, name)
        else:
            validate_name(ref)
            matches = self._entries(" AND s.name=?", ref)
        if not matches:
            raise ValueError("未找到范围内的技能")
        if len(matches) > 1:
            raise ValueError("存在同名技能，请指定 project/名称 或 global/名称")
        return matches[0]

    def snapshot(self, ref: str | int, *, version: int | None = None) -> SkillVersion:
        """Inspect a stored version even if its source file is no longer available."""
        item = self.get(ref)
        if version is None:
            version = item.version
        if type(version) is not int or not 1 <= version <= item.version:
            raise ValueError("无效的技能版本")
        row = self.db.execute(
            """SELECT parent_version,author,reason,created_at,source,content_hash,rule_map
               FROM skill_versions WHERE skill_id=? AND version=?""",
            (item.id, version),
        ).fetchone()
        if row is None:
            raise ValueError("技能快照缺失")
        return self._decode_snapshot(item, version, row)

    @staticmethod
    def _decode_snapshot(item: SkillInfo, version: int, row: tuple) -> SkillVersion:
        if not row[4]:
            raise ValueError("来源记忆已遗忘，不能查看或恢复该版本")
        doc = parse_skill(row[4], directory_name=item.name)
        if doc.content_hash != row[5]:
            raise ValueError("技能快照校验失败")
        try:
            rules = tuple(RuleRevision(**r) for r in json.loads(row[6]))
            if any(not isinstance(rule.id, str) for rule in rules):
                raise ValueError
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("技能规则映射格式无效") from exc
        return SkillVersion(item.id, version, *row[:4], doc, rules)

    def _check_file(self, item: SkillInfo, *, replacing: bool = False) -> None:
        if item.archived:
            raise ValueError("技能已归档，请先恢复并核对文件")
        if item.status == "invalid" and self.withdrawn(skill_id=item.id):
            raise ValueError("来源记忆已纠正或遗忘，技能已暂停")
        if item.held and not replacing:
            raise ValueError(
                f"来源示范收到负面评价，技能已暂停。详情见 /skills show {item.ref}"
            )
        if item.status != "ready":
            raise ValueError("技能文件不可用，请重新扫描")
        directory = "bundled" if item.origin == "bundled" else item.ref.split("/")[0]
        try:
            current = self._dirs[directory].read(item.name)
        except (ValueError, OSError) as exc:
            raise ValueError("技能文件不可用，请重新扫描") from exc
        if text_hash(current) != item.content_hash:
            raise ValueError("技能文件已变化，请重新扫描并确认版本")

    def resolve(self, ref: str | int) -> SkillVersion:
        """Return only a currently usable, approved version for activation."""
        item = self.get(ref)
        if not item.enabled:
            raise ValueError("技能未启用")
        self._check_file(item)
        result = self.snapshot(item.id, version=item.version)
        if self.get(item.id) != item:
            raise ValueError("技能状态已变化，请重新选择")
        return result

    def still_authorized(self, snapshot: SkillVersion, revocations: int) -> bool:
        item = self.get(snapshot.skill_id)
        if (
            not item.enabled
            or item.status != "ready"
            or item.held
            or item.revocations != revocations
        ):
            return False
        # A later version can be independent of a withdrawn rollout.
        return item.version == snapshot.version or (
            not self.version_held(item.id, snapshot.version)
            and not self.db.execute(
                "SELECT 1 FROM skill_withdrawn_versions WHERE skill_id=? AND version=?",
                (item.id, snapshot.version),
            ).fetchone()
        )

    def _index(self, item: SkillInfo, doc: SkillDocument) -> None:
        fields = (
            item.name,
            " ".join((*item.aliases, *item.local_aliases)),
            item.description,
            " ".join(r.text for r in doc.rules if r.kind == "prerequisite"),
            " ".join(item.categories),
            doc.body,
        )
        self.db.execute(
            """INSERT INTO skill_fts(rowid,name,aliases,description,conditions,categories,body)
               VALUES(?,?,?,?,?,?,?)""",
            (item.id, *(" ".join(terms(value)) for value in fields)),
        )

    def _editable(self, ref: str | int, version: int) -> SkillInfo:
        item = self.get(ref)
        if type(version) is not int or version != item.version:
            raise ValueError("请核对当前技能版本")
        if not item.workspace and ref != item.ref:
            raise ValueError("修改全局技能请明确指定 global/名称")
        return item

    def set_local_aliases(
        self, ref: str | int, aliases: list[str] | tuple[str, ...], *, version: int
    ) -> SkillInfo:
        """Replace local trigger phrases without editing the upstream document."""
        if not isinstance(aliases, (list, tuple)) or len(aliases) > 32:
            raise ValueError("请提供最多 32 条技能别名")
        labels = {}
        for label in aliases:
            if (
                not isinstance(label, str)
                or not label.isprintable()
                or not 1 <= len(label.strip()) <= 128
            ):
                raise ValueError("别名应为 1～128 个可打印字符")
            labels.setdefault(normalize(label), label.strip())
        values = tuple(labels.values())
        with write_transaction(self.db):
            item = self._editable(ref, version)
            if item.local_aliases == values:
                return item
            self.db.execute(
                "UPDATE skills SET local_aliases=? WHERE id=?",
                (json.dumps(values), item.id),
            )
            if item.enabled:
                words = terms(" ".join((*item.aliases, *values)))
                self.db.execute(
                    "UPDATE skill_fts SET aliases=? WHERE rowid=?",
                    (" ".join(words), item.id),
                )
            return self.get(item.id)

    def set_enabled(self, ref: str | int, enabled: bool, *, version: int) -> SkillInfo:
        """Bind the user's decision to the version they inspected."""
        with write_transaction(self.db):
            item = self._editable(ref, version)
            if type(enabled) is not bool:
                raise ValueError("请核对启停参数")
            if enabled:
                self._check_file(item)
            if enabled != item.enabled:
                self.db.execute(
                    "UPDATE skills SET enabled=? WHERE id=?", (enabled, item.id)
                )
                if enabled:
                    self._index(item, self.snapshot(item.id).document)
            return self.get(item.id)

    def rebuild_index(self) -> None:
        with write_transaction(self.db):
            self.db.execute(
                "DELETE FROM skill_fts WHERE rowid IN (SELECT id FROM skills WHERE workspace IN ('',?))",
                (self.workspace,),
            )
            # A hold is reversible without re-indexing the library.
            for item in self.list(include_disabled=True):
                if item.enabled:
                    self._index(item, self.snapshot(item.id).document)

    def matching_import(self, ref: str, content_hash: str) -> SkillInfo | None:
        """Allow a repeat install only when both the snapshot and disk still match."""
        scope, name = _qualified(ref)
        workspace = self.workspace if scope == "project" else ""
        rows = self._entries(" AND s.workspace=? AND s.name=?", workspace, name)
        if not rows:
            return None
        item = rows[0]
        if item.origin != "imported" or item.content_hash != content_hash:
            raise ValueError("同名技能已存在，安装不能覆盖当前版本")
        self._check_file(item)
        return item

    def register(self, ref: str, *, origin: Origin = "user") -> SkillInfo:
        """Register an already placed file. Only the package can supply bundled skills."""
        scope, name = _qualified(ref)
        if origin not in _OWNERS or origin == "bundled":
            raise ValueError("无效的技能来源")
        with write_transaction(self.db):
            if scope == "global" and name in self._dirs["bundled"].names():
                raise ValueError("与随附技能同名")
            source = self._dirs[scope].read(name)
            doc = parse_skill(source, directory_name=name)
            return self._save(scope, doc, origin)

    def rollback(self, ref: str, target: int, *, version: int) -> SkillInfo:
        """Restore a past snapshot as a new, disabled local version."""
        if self.db.in_transaction:
            raise ValueError("请在事务外回滚技能")
        scope, _ = _qualified(ref)
        item = self._editable(ref, version)
        if type(target) is not int or not 1 <= target < version:
            raise ValueError("无效的技能版本")
        prior = self.snapshot(item.id, version=target).document
        if prior.content_hash == item.content_hash:
            raise ValueError("请选择与当前内容不同的历史版本")
        with publication(self, scope, prior, current=item):
            return self._save(scope, prior, None, rollback_from=target)

    def _save(
        self,
        scope: str,
        doc: SkillDocument,
        origin: Origin | None,
        *,
        rollback_from: int | None = None,
        upstream: bool = False,
        learning_author: str | None = None,
        edit: Edit | None = None,
        rollout: bool = False,
    ) -> SkillInfo:
        workspace = self.workspace if scope == "project" else ""
        existing = self._entries(" AND s.workspace=? AND s.name=?", workspace, doc.name)
        old = existing[0] if existing else None
        if old and self.withdrawn(skill_id=old.id):
            raise ValueError("来源记忆已纠正或遗忘，不能恢复该技能")
        if old and old.archived:
            raise ValueError("技能已归档，请先恢复再登记")
        if old and origin and old.origin != origin:
            raise ValueError("不能更换已登记技能的来源")
        if old and not upstream and old.content_hash == doc.content_hash:
            if old.status != "ready":
                self.db.execute(
                    "UPDATE skills SET status='ready' WHERE id=?", (old.id,)
                )
            return self.get(old.id)

        previous = self.snapshot(old.id) if old else None
        if old:
            skill_id = old.id
            version = old.version + 1
            self.db.execute(
                "UPDATE skills SET version=?,status='ready',enabled=0 WHERE id=?",
                (version, skill_id),
            )
        else:
            origin = origin or "user"
            version = 1
            skill_id = self.db.execute(
                """INSERT INTO skills(workspace,name,origin,owner,version,status)
                   VALUES(?,?,?,?,1,'ready')""",
                (
                    workspace,
                    doc.name,
                    origin,
                    "user" if learning_author else _OWNERS[origin],
                ),
            ).lastrowid
        # A direct reversal of a batch also preserves the original rule positions.
        undo_batch = bool(
            previous
            and previous.reason == "learn:rollout"
            and rollback_from is not None
            and rollback_from == previous.parent_version
        )
        rules = revisions(doc, previous, edit=edit, replacements=rollout or undo_batch)
        author = _OWNERS[origin] if origin else "local"
        reason = "file_changed" if old else "registered"
        if upstream:
            author, reason = "external", "upstream_update"
        if rollback_from is not None:
            author, reason = "user", f"rollback:v{rollback_from}"
        if learning_author:
            author, reason = learning_author, "learn:patch" if edit else "learn:draft"
        if rollout:
            author, reason = "agent", "learn:rollout"
        self.db.execute(
            """INSERT INTO skill_versions(skill_id,version,parent_version,source,content_hash,
               description,aliases,categories,rule_map,author,reason,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                skill_id,
                version,
                old.version if old else None,
                doc.source,
                doc.content_hash,
                doc.description,
                json.dumps(_labels(doc, "aliases")),
                json.dumps(_labels(doc, "categories", "tags")),
                json.dumps([asdict(r) for r in rules]),
                author,
                reason,
                time(),
            ),
        )
        if old and schema_version(self.db) >= 22:
            parent = rollback_from or old.version
            if self.version_held(skill_id, parent):
                raise ValueError("来源示范收到负面评价，不能从该版本继续更新或恢复")
            if self.db.execute(
                "SELECT 1 FROM skill_withdrawn_versions WHERE skill_id=? AND version=?",
                (skill_id, parent),
            ).fetchone():
                raise ValueError("来源已失效，不能恢复该版本")
            self.db.execute(
                """INSERT INTO skill_rollout_inputs(skill_id,version,turn_id)
                   SELECT skill_id,?,turn_id FROM skill_rollout_inputs WHERE skill_id=? AND version=?""",
                (version, skill_id, parent),
            )
        return self.get(skill_id)

    def _discover(self, issues: list[ScanIssue]) -> dict[str, str]:
        found = {}
        for directory, root in self._dirs.items():
            scope = "project" if directory == "project" else "global"
            try:
                for name in root.names():
                    ref = f"{scope}/{name}"
                    found[ref] = directory if ref not in found else "conflict"
            except (ValueError, OSError) as exc:
                issues.append(ScanIssue(directory, str(exc)))
        return found

    def scan(self) -> tuple[ScanIssue, ...]:
        """Reconcile this project and global files without locking out other session writers."""
        recover(self)
        issues: list[ScanIssue] = []
        prior = self.list(include_disabled=True)
        existing = {s.ref: s for s in prior}
        found = self._discover(issues)
        changed = []
        unavailable = []
        for ref in sorted(existing.keys() | found.keys()):
            directory = found.get(ref)
            old = existing.get(ref)
            if old and old.archived:
                continue
            if old and old.held:
                issues.append(ScanIssue(ref, "来源示范收到负面评价，技能已暂停"))
                continue
            if old and old.status == "invalid" and self.withdrawn(skill_id=old.id):
                issues.append(ScanIssue(ref, "来源记忆已纠正或遗忘，技能已暂停"))
                continue
            if directory is None:
                status = "missing"
            elif directory == "conflict" or (
                old and (old.origin == "bundled") != (directory == "bundled")
            ):
                status = "conflict"
                issues.append(ScanIssue(ref, "全局与随附技能同名，不能覆盖"))
            else:
                name = ref.split("/")[1]
                try:
                    source = self._dirs[directory].read(name)
                    if (
                        old
                        and old.status == "ready"
                        and text_hash(source) == old.content_hash
                    ):
                        continue
                    doc = parse_skill(source, directory_name=name)
                except FileNotFoundError:
                    status = "missing"
                    issues.append(ScanIssue(ref, "缺少 SKILL.md"))
                except (ValueError, OSError) as exc:
                    status = "invalid"
                    issues.append(ScanIssue(ref, str(exc)))
                else:
                    changed.append((directory, doc))
                    continue
            if old and old.status != status:
                unavailable.append((status, old.id))

        if changed or unavailable:
            with write_transaction(self.db):
                # A concurrent scan or approval must not be overwritten by our older view.
                if prior != self.list(include_disabled=True):
                    raise ValueError("扫描期间技能状态已变化，请重新扫描")
                for directory, doc in changed:
                    origin = "bundled" if directory == "bundled" else None
                    self._save(directory, doc, origin)
                self.db.executemany(
                    "UPDATE skills SET status=?,enabled=0 WHERE id=?", unavailable
                )
        return tuple(issues)
