"""User-initiated, offline migration. Preview and commit share one planner."""

import hashlib
import json
import os
import stat
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, uuid5

from lepus_agent.storage.transaction import new_transaction

from .policy import MemoryPolicy
from .snapshot import MAX_BYTES, Edge, Snapshot, Version, capture, decode
from .store import COLUMNS, TABLES, AtomicStore, Memory, _fingerprint, content_digest


def _path(home: Path, name: str) -> Path:
    directory = home / "transfers"
    if (
        not name.isprintable()
        or Path(name).name != name
        or Path(name).suffix != ".jsonl"
        or "\\" in name
    ):
        raise ValueError("请只提供 .jsonl 文件名，文件保存在资料目录的 transfers/ 下")
    if directory.is_symlink() or (directory / name).is_symlink():
        raise ValueError("迁移目录与文件不能使用符号链接")
    return directory / name


def export_file(
    store: AtomicStore,
    home: Path,
    policy: MemoryPolicy,
    name: str,
    *,
    shared: bool = False,
    history: bool = False,
    declarations: bool = False,
) -> str:
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    path = _path(home, name)
    with new_transaction(store.db, write=False):
        snapshot, skipped = capture(
            store, shared=shared, history=history, declarations=declarations
        )
    raw = snapshot.encode()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Publish the complete private file in one operation. Never replace a backup.
    with NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(raw)
        temp.flush()
        os.fsync(temp.fileno())
        try:
            os.link(temp.name, path)
        except FileExistsError as exc:
            raise ValueError("迁移文件已存在，请换一个名称") from exc
    return (
        f"已导出 {len(snapshot.records)} 条记忆、{len(snapshot.edges)} 条关系，"
        f"跳过 {skipped} 条疑似包含凭据的记忆。\n{path}"
    )


@dataclass
class Plan:
    additions: dict[str, str] = field(default_factory=dict)
    duplicates: dict[str, str] = field(default_factory=dict)
    conflicts: dict[str, str] = field(default_factory=dict)
    links: list[Edge] = field(default_factory=list)
    skipped_links: int = 0

    def describe(self, snapshot: Snapshot, token: str | None) -> str:
        scope = "全局" if snapshot.shared else "当前项目"
        action = "预览" if token else "已导入"
        versions = sum(len(snapshot.records[k]) for k in self.additions)
        lines = [
            f"{action} · {scope} · 新增 {len(self.additions)} 条记忆（{versions} 个版本） · 重复 {len(self.duplicates)} · 冲突 {len(self.conflicts)}",
            f"新增关系 {len(self.links)} · 跳过关系 {self.skipped_links}",
        ]
        for key, reason in self.conflicts.items():
            lines.append(f"跳过 {key} · {reason}")
        if token:
            for key in self.additions:
                v = snapshot.records[key][-1]
                label = "声明" if v.declared else v.kind
                if v.archived:
                    label += " · 已归档"
                if v.domain:
                    label += f" · 领域 {v.domain}"
                if v.signal and not v.declared:
                    label += f" · 画像线索 {v.signal}"
                if v.importance is not None:
                    label += f" · 重要性 {v.importance:g}"
                if v.confidence is not None:
                    label += f" · 可信度 {v.confidence:g}"
                lines.append(
                    f"+ {key} v{v.version} · {label} · {json.dumps(v.content, ensure_ascii=False)}"
                )
            if self.additions or self.links:
                lines.append(f"尚未写入。核对文件后在原命令后追加 --apply {token}")
            else:
                lines.append("没有可写入的变更")
        return "\n".join(lines)


def _equivalent(left: Version, right: Version) -> bool:
    # Two independent manual saves normally have slightly different creation times.
    automatic = all(abs(v.recorded_at - v.valid_from) < 1 for v in (left, right))
    return (
        replace(
            left,
            id=right.id,
            version=right.version,
            sources=right.sources,
            recorded_at=right.recorded_at,
            valid_from=right.valid_from if automatic else left.valid_from,
        )
        == right
    )


def _plan(store: AtomicStore, snapshot: Snapshot) -> Plan:
    scope = "" if snapshot.shared else store.workspace
    plan = Plan()
    db = store.db
    blocks = {
        row[0]
        for row in db.execute(
            "SELECT digest FROM memory_import_blocks WHERE workspace=?", (scope,)
        )
    }
    by_id: dict[str, dict[int, Version]] = {}
    by_content: dict[tuple[str, float | None], Version] = {}
    declared = set()

    def index(key: str, v: Version) -> None:
        by_id.setdefault(key, {})[v.version] = v
        by_content[content_digest(v.content), v.occurred_at] = v
        if v.declared and not v.archived and not v.closed_by:
            declared.add(v.signal.partition("=")[0])

    local_rows = {}
    for row in db.execute(
        f"SELECT {COLUMNS} FROM {TABLES} WHERE m.workspace=? ORDER BY v.id", (scope,)
    ):
        item = Memory(*row)
        v = Version.from_memory(item, [])
        index(v.id, v)
        local_rows[v.ref] = item.rowid

    mapped = {}
    for key, versions in snapshot.records.items():
        last = versions[-1]
        # A different project's ID must never provide a link into that project.
        alternative = uuid5(NAMESPACE_URL, f"lepus:{scope}:{key}").hex
        target = key
        if key not in by_id and (
            alternative in by_id
            or db.execute("SELECT 1 FROM memories WHERE id=?", (key,)).fetchone()
        ):
            target = alternative
        if any(_fingerprint("id", i) in blocks for i in (key, alternative)) or any(
            content_digest(v.content) in blocks for v in versions
        ):
            plan.conflicts[key] = "已遗忘"
            continue
        existing = by_id.get(target)
        match = by_content.get((content_digest(last.content), last.occurred_at))
        if existing:
            if max(existing) != last.version or any(
                v.version not in existing or not _equivalent(v, existing[v.version])
                for v in versions
            ):
                plan.conflicts[key] = "同 ID 的本地版本不同"
                continue
            plan.duplicates[key] = target
            mapped.update((v.ref, f"{target}/{v.version}") for v in versions)
        elif match:
            if len(versions) != 1 or not _equivalent(last, match):
                plan.conflicts[key] = "正文已有不同的版本、分类或有效期"
                continue
            plan.duplicates[key] = match.id
            mapped[last.ref] = match.ref
        elif (
            last.declared
            and not last.archived
            and last.signal.partition("=")[0] in declared
        ):
            plan.conflicts[key] = "本地已有同键声明"
        else:
            plan.additions[key] = target
            for v in versions:
                local = replace(v, id=target)
                index(target, local)
                mapped[v.ref] = local.ref

    seen = set()
    for edge in snapshot.edges:
        src = mapped.get(edge.source)
        dst = mapped.get(edge.target)
        if not src or not dst or src == dst:
            plan.skipped_links += 1
            continue
        rel = edge.relation
        if rel in ("related_event", "same_entity") and src > dst:
            src, dst = dst, src
        link = Edge(src, dst, rel)
        if link in seen or (
            src in local_rows
            and dst in local_rows
            and db.execute(
                "SELECT 1 FROM memory_edges WHERE src=? AND dst=? AND relation=?",
                (local_rows[src], local_rows[dst], rel),
            ).fetchone()
        ):
            continue
        seen.add(link)
        plan.links.append(link)
    return plan


def _apply(store: AtomicStore, snapshot: Snapshot, plan: Plan) -> None:
    db = store.db
    scope = "" if snapshot.shared else store.workspace
    for key, target in plan.additions.items():
        versions = snapshot.records[key]
        last = versions[-1]
        db.execute(
            "INSERT INTO memories(id,workspace,kind,version,archived) VALUES(?,?,?,?,?)",
            (target, scope, last.kind, last.version, last.archived),
        )
        for v in versions:
            rowid = store._insert(
                target,
                v.version,
                v.content,
                v.aliases,
                v.valid_from,
                v.valid_until,
                v.occurred_at,
                v.domain,
                v.signal,
                v.declared,
                recorded_at=v.recorded_at,
                closed_by=v.closed_by,
                link_aliases=False,
                importance=v.importance,
                confidence=v.confidence,
                confirmed_at=v.confirmed_at,
            )
            db.executemany(
                "INSERT INTO memory_sources VALUES(?,?,?,?)",
                (
                    (
                        rowid,
                        "import-" + source,
                        f"import-{target}/{v.version}",
                        content_digest(v.content),
                    )
                    for source in v.sources
                ),
            )

    def resolve(ref: str) -> int:
        key, version = ref.split("/")
        return store.get(key, history=True, version=int(version)).rowid

    for edge in plan.links:
        store._edge(resolve(edge.source), resolve(edge.target), edge.relation)


def import_file(
    store: AtomicStore,
    home: Path,
    policy: MemoryPolicy,
    name: str,
    *,
    shared: bool = False,
    declarations: bool = False,
    apply: str | None = None,
) -> str:
    if policy.read == "off" or (apply is not None and policy.write == "off"):
        raise ValueError("预览需要开启长期读取，导入还需要开启长期写入")
    path = _path(home, name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("只能导入普通文件")
        raw = source.read(MAX_BYTES + 1)
    snapshot = decode(raw, shared=shared, declarations=declarations)
    with new_transaction(store.db, write=apply is not None):
        plan = _plan(store, snapshot)
        token = _fingerprint(
            str(home.resolve()),
            store.workspace,
            hashlib.sha256(raw).hexdigest(),
            asdict(plan),
        )[:16]
        if apply is None:
            return plan.describe(snapshot, token)
        if token != apply:
            raise ValueError("确认码不匹配或文件、项目、导入计划已变化，请重新预览")
        _apply(store, snapshot, plan)
    return plan.describe(snapshot, None)
