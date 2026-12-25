"""Workspace-scoped, versioned atomic memories. Mutations use short transactions."""

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from time import time
from typing import Protocol, runtime_checkable
from uuid import uuid4

from lepus_agent.shared.lexical import normalize, terms
from lepus_agent.storage.transaction import new_transaction, write_transaction
from lepus_agent.tracing import Observer, Trace, trace_for

from .lifecycle import assess, validate_ratings
from .policy import DEFAULT_POLICY, RetrievalConfig
from .temporal import EventWindow

type Clock = Callable[[], float]


def system_time() -> float:
    return time()


KINDS = ("fact", "event", "preference", "decision", "plan", "experience", "constraint")
RELATIONS = {
    "caused_by": 1.0,
    "depends_on": 0.9,
    "supports": 0.8,
    "related_event": 0.6,
    "same_entity": 0.25,
}
COLUMNS = """v.id, m.id, m.version, v.version, v.content, m.kind, m.workspace, m.archived,
    v.recorded_at, v.occurred_at, v.valid_from, v.valid_until, v.closed_by, v.aliases,
    v.domain, v.signal, v.declared, v.importance, v.confidence, v.confirmed_at"""
TABLES = "memory_versions v JOIN memories m ON m.id=v.memory_id"


@runtime_checkable
class ForgetObserver(Protocol):
    """Optional capability of a host-managed connection."""

    def finish_forget(self) -> None: ...


@dataclass(frozen=True)
class Memory:
    rowid: int
    id: str
    latest: int
    version: int
    content: str
    kind: str
    workspace: str
    archived: bool
    recorded_at: float
    occurred_at: float | None
    valid_from: float
    valid_until: float | None
    closed_by: str | None
    aliases_json: str
    domain: str
    signal: str
    declared: bool
    importance: float | None
    confidence: float | None
    confirmed_at: float | None
    now: Clock = field(default=system_time, compare=False, repr=False, kw_only=True)

    @property
    def aliases(self) -> list[str]:
        return json.loads(self.aliases_json)

    def status(self, at: float | None = None) -> str:
        at = self.now() if at is None else at
        if self.archived:
            return "archived"
        if self.closed_by == "corrected":
            return "corrected"
        if self.valid_from > at:
            return "pending"
        if self.valid_until is not None and self.valid_until <= at:
            return self.closed_by or "expired"
        return "active"


@dataclass(frozen=True)
class View:
    """Apply this predicate before ranking or traversing any edge."""

    workspace: str
    history: bool = False
    at: float | None = None
    events: EventWindow | None = None

    def predicate(self) -> tuple[str, tuple]:
        _timestamp(self.at)
        if self.history and self.at is not None:
            raise ValueError("不能同时指定历史记录和查询时点")
        visible = "m.workspace IN ('', ?)"
        if self.history:
            return visible, (self.workspace,)
        at = time() if self.at is None else self.at
        where = (
            visible
            + """ AND m.archived=0 AND v.closed_by IS NOT 'corrected'
            AND v.valid_from<=? AND (v.valid_until IS NULL OR v.valid_until>?)"""
        )
        params = (self.workspace, at, at)
        if self.events:
            if self.events.spanning:
                where += " AND (v.id IN (SELECT value FROM json_each(?)) OR v.occurred_at>=?) AND v.occurred_at<?"
                params += (json.dumps(self.events.spanning),)
            else:
                where += " AND v.occurred_at>=? AND v.occurred_at<?"
            if self.events.mode == "plans":
                where += " AND m.kind='plan'"
            elif self.events.mode == "actual":
                where += " AND m.kind!='plan'"
            params += (self.events.start, self.events.stop)
        return where, params


def _timestamp(value: float | None) -> None:
    if value is not None and (
        type(value) not in (float, int) or not math.isfinite(value)
    ):
        raise ValueError("时间必须为有效的 Unix 时间戳")


def _checked_clock(now: Clock) -> Clock:
    def read() -> float:
        value = now()
        if value is None:
            raise ValueError("业务时钟须返回 Unix 时间戳")
        _timestamp(value)
        return value

    return read


def _validate(content: str, aliases: list[str]) -> tuple[str, list[str]]:
    if (
        not isinstance(content, str)
        or not 0 < len(content.strip()) <= 2000
        or "\0" in content
    ):
        raise ValueError("原子记忆须为 1～2000 个字符")
    if (
        not isinstance(aliases, list)
        or len(aliases) > 10
        or any(
            not isinstance(a, str) or not 0 < len(a.strip()) <= 80 or "\0" in a
            for a in aliases
        )
    ):
        raise ValueError("别名必须是不超过 10 项的短文本列表")
    return content.strip(), sorted({normalize(a) for a in aliases})


def classify(domain: str, signal: str) -> tuple[str, str]:
    """Normalize a broad category and an optional, reviewable preference signal."""
    if not isinstance(domain, str) or not domain.isprintable() or len(domain) > 60:
        raise ValueError("领域须为不超过 60 字的单行文本")
    if not isinstance(signal, str) or not signal.isprintable():
        raise ValueError("画像线索须为单行文本")
    if signal:
        key, _, value = signal.partition("=")
        key, value = normalize(key), value.strip()
        if not 0 < len(key) <= 40 or "=" in key or not 0 < len(value) <= 120:
            raise ValueError("请用 键=值 表示画像线索，键最多 40 字，值最多 120 字")
        signal = f"{key}={value}"
    return normalize(domain), signal


def content_digest(text: str) -> str:
    return _fingerprint("text", normalize(" ".join(text.split())))


class AtomicStore:
    """Store L0 facts in the same database as the originating run."""

    def __init__(
        self,
        db: sqlite3.Connection,
        workspace: Path,
        turn_id: str,
        *,
        now: Clock = system_time,
        on_trace: Observer | Trace | None = None,
    ):
        self.now = now if now is system_time else _checked_clock(now)
        self.trace = trace_for(on_trace, turn_id)
        self.db = db
        self.workspace = str(workspace.resolve())
        self.turn_id = turn_id

    def view(self, history: bool = False, at: float | None = None) -> View:
        return View(
            self.workspace, history, at if history or at is not None else self.now()
        )

    @property
    def supports_cards(self) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_cards'"
            ).fetchone()
            is not None
        )

    @property
    def card_sources(self) -> str:
        # Read-only tools can inspect a profile before its first upgrade.
        return (
            "memory_cards"
            if self.supports_cards
            else "(SELECT NULL AS version_id, NULL AS session_id WHERE 0)"
        )

    def memory(self, row: tuple) -> Memory:
        return Memory(*row, now=self.now)

    def get(
        self,
        memory_id: str,
        *,
        history: bool = False,
        at: float | None = None,
        version: int | None = None,
    ) -> Memory:
        where, params = self.view(history, at).predicate()
        row = self.db.execute(
            f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where} AND m.id=?
                AND (? IS NULL OR v.version=?) ORDER BY v.version DESC LIMIT 1""",
            (*params, memory_id, version, version),
        ).fetchone()
        if row is None:
            raise ValueError("未找到范围内的记忆或指定版本")
        return self.memory(row)

    def sources(self, memory: Memory) -> list[str]:
        item = self.get(memory.id, history=True, version=memory.version)
        return [
            r[0]
            for r in self.db.execute(
                "SELECT DISTINCT turn_id FROM memory_sources WHERE version_id=?",
                (item.rowid,),
            )
        ]

    def recent(
        self,
        *,
        history: bool = False,
        at: float | None = None,
        limit: int = 20,
        offset: int = 0,
        since: float | None = None,
        before: float | None = None,
    ) -> list[Memory]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit 应为 1～100，offset 不能为负数")
        where, params = self.view(history, at).predicate()
        rows = self.db.execute(
            f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where}
            AND (? IS NULL OR v.occurred_at>=?) AND (? IS NULL OR v.occurred_at<?)
            ORDER BY v.recorded_at DESC, v.id DESC LIMIT ? OFFSET ?""",
            (*params, since, since, before, before, limit, offset),
        )
        return [self.memory(row) for row in rows]

    def review_due(
        self, limit: int = 20, *, config: RetrievalConfig = DEFAULT_POLICY.retrieval
    ) -> list[Memory]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 应为 1～100")
        now = self.now()
        where, params = View(self.workspace, at=now).predicate()
        rows = self.db.execute(
            f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where}
            ORDER BY coalesce(v.confirmed_at,v.recorded_at),v.id""",
            params,
        )
        items = []
        for row in rows:
            item = self.memory(row)
            if assess(item, now, config=config).warning:
                items.append(item)
                if len(items) == limit:
                    break
        return items

    def _editable(
        self, memory_id: str, version: int, *, allow_global: bool = False
    ) -> Memory:
        item = self.get(memory_id, history=True)
        if not item.workspace and not allow_global:
            raise ValueError("全局记忆只能由用户直接修改")
        if type(version) is not int or version != item.version:
            raise ValueError("记忆版本已变化，请重新读取")
        return item

    def _edge(self, src: int, dst: int, relation: str) -> None:
        if relation not in RELATIONS or src == dst:
            raise ValueError("不支持的关系或自连接")
        self.db.execute(
            "INSERT OR IGNORE INTO memory_edges VALUES(?,?,?,?)",
            (src, dst, relation, RELATIONS[relation]),
        )
        if relation in {"same_entity", "related_event"}:
            self.db.execute(
                "INSERT OR IGNORE INTO memory_edges VALUES(?,?,?,?)",
                (dst, src, relation, RELATIONS[relation]),
            )

    def link(self, source: Memory, target: Memory, relation: str) -> None:
        """Connect two current versions in this project, without creating a new fact."""
        with write_transaction(self.db):
            left = self._editable(source.id, source.version)
            right = self._editable(target.id, target.version)
            if left.status() != "active" or right.status() != "active":
                raise ValueError("只能关联当前有效的记忆版本")
            self._edge(left.rowid, right.rowid, relation)

    def _insert(
        self,
        memory_id: str,
        version: int,
        content: str,
        aliases: list[str],
        start: float,
        end: float | None,
        occurred: float | None,
        domain: str,
        signal: str,
        declared: bool,
        *,
        recorded_at: float | None = None,
        closed_by: str | None = None,
        link_aliases: bool = True,
        importance: float | None = None,
        confidence: float | None = None,
        confirmed_at: float | None = None,
    ) -> int:
        if end is not None and end <= start:
            raise ValueError("有效期结束时间必须晚于开始时间")
        rowid = self.db.execute(
            """INSERT INTO memory_versions
          (memory_id, version, content, aliases, recorded_at, occurred_at, valid_from, valid_until,
           domain, signal, declared, closed_by, importance, confidence, confirmed_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                memory_id,
                version,
                content,
                json.dumps(aliases, ensure_ascii=False),
                self.now() if recorded_at is None else recorded_at,
                occurred,
                start,
                end,
                domain,
                signal,
                declared,
                closed_by,
                importance,
                confidence,
                confirmed_at,
            ),
        ).lastrowid
        self.db.execute(
            "INSERT INTO memory_fts(rowid,terms,aliases) VALUES(?,?,?)",
            (
                rowid,
                " ".join(terms(content)),
                " ".join(t for a in aliases for t in terms(a)),
            ),
        )
        for alias in aliases:
            self.db.execute("INSERT INTO memory_aliases VALUES(?,?)", (alias, rowid))
            if not link_aliases:
                continue
            # A shared explicit entity is weak evidence. Bound fan-out for popular names.
            neighbors = self.db.execute(
                f"""SELECT v.id FROM {TABLES}
                JOIN memory_aliases a ON a.version_id=v.id
                WHERE a.alias=? AND m.workspace=(SELECT workspace FROM memories WHERE id=?)
                AND m.id!=? AND m.archived=0 AND v.version=m.version
                ORDER BY v.id DESC LIMIT 5""",
                (alias, memory_id, memory_id),
            ).fetchall()
            for (neighbor,) in neighbors:
                self._edge(rowid, neighbor, "same_entity")
        return rowid

    def _existing(self, operation: str, fingerprint: str) -> Memory | None:
        if self.db.execute(
            "SELECT 1 FROM memory_forgotten WHERE turn_id=? AND operation_id=?",
            (self.turn_id, operation),
        ).fetchone():
            raise ValueError("已遗忘的操作不能重放")
        row = self.db.execute(
            """SELECT s.fingerprint,v.memory_id,v.version FROM memory_sources s
            JOIN memory_versions v ON v.id=s.version_id WHERE s.turn_id=? AND s.operation_id=?""",
            (self.turn_id, operation),
        ).fetchone()
        if not row:
            return None
        if row[0] != fingerprint:
            raise ValueError("同一操作 ID 不能提交不同的内容")
        return self.get(row[1], version=row[2], history=True)

    def _source(self, rowid: int, operation: str, fingerprint: str) -> None:
        self.db.execute(
            "INSERT INTO memory_sources VALUES(?,?,?,?)",
            (rowid, self.turn_id, operation, fingerprint),
        )

    def mutation(self, action: str, operation: str | None = None):
        # A host transaction owns its outcome. Do not call observers inside it.
        if not self.trace or self.db.in_transaction:
            return nullcontext()
        return self.trace.span(
            "memory.write",
            action=action,
            operation_id=operation,
            source_turn=self.turn_id,
        )

    def record(
        self,
        content: str,
        *,
        kind: str = "fact",
        aliases: list[str] | None = None,
        related_id: str | None = None,
        relation: str = "related_event",
        valid_from: float | None = None,
        valid_until: float | None = None,
        occurred_at: float | None = None,
        global_scope: bool = False,
        operation: str | None = None,
        domain: str = "",
        signal: str = "",
        declared: bool = False,
        importance: float | None = None,
        confidence: float | None = None,
        card_session: str | None = None,
        card_title: str = "用户指定",
    ) -> Memory:
        validate_ratings(importance, confidence)
        content, aliases = _validate(content, [] if aliases is None else aliases)
        domain, signal = classify(domain, signal)
        if declared and (kind != "preference" or not signal or content != signal):
            raise ValueError("声明须与偏好内容一致")
        if kind not in KINDS:
            raise ValueError("未知的记忆类型")
        for timestamp in (valid_from, valid_until, occurred_at):
            _timestamp(timestamp)
        workspace = "" if global_scope else self.workspace
        operation = operation or uuid4().hex
        isolated = card_session is not None
        if isolated and (not card_session or global_scope):
            raise ValueError("会话情境只允许项目作用域")
        fingerprint = _fingerprint(
            *(("episode", card_session, card_title) if isolated else ("record",)),
            workspace,
            kind,
            content,
            aliases,
            related_id,
            relation,
            valid_from,
            valid_until,
            occurred_at,
            *((domain, signal, declared) if domain or signal else ()),
            *(
                (importance, confidence)
                if importance is not None or confidence is not None
                else ()
            ),
        )
        with self.mutation("record", operation) as info, write_transaction(self.db):
            existing = self._existing(operation, fingerprint)
            if existing:
                return written(info, existing, "idempotent")
            row = (
                None
                if isolated
                else self.db.execute(
                    f"""SELECT m.id,v.id,v.importance,v.confidence FROM {TABLES}
                WHERE m.workspace=? AND m.archived=0 AND v.version=m.version AND m.kind=?
                AND v.content=? AND v.aliases=? AND v.occurred_at IS ? AND v.valid_until IS ?
                AND (v.valid_from=? OR (? IS NULL AND v.valid_from<=?))
                AND v.domain=? AND v.signal=? AND v.declared=?
                AND NOT EXISTS(SELECT 1 FROM {self.card_sources} WHERE version_id=v.id) LIMIT 1""",
                    (
                        workspace,
                        kind,
                        content,
                        json.dumps(aliases, ensure_ascii=False),
                        occurred_at,
                        valid_until,
                        valid_from,
                        valid_from,
                        self.now(),
                        domain,
                        signal,
                        declared,
                    ),
                ).fetchone()
            )
            if row:
                memory_id, rowid, previous_importance, previous_confidence = row
                if (importance is not None and importance != previous_importance) or (
                    confidence is not None and confidence != previous_confidence
                ):
                    raise ValueError("记忆已存在，请使用 rate 和版本号修改评分")
            else:
                memory_id = uuid4().hex
                self.db.execute(
                    "INSERT INTO memories(id,workspace,kind,version) VALUES(?,?,?,1)",
                    (memory_id, workspace, kind),
                )
                rowid = self._insert(
                    memory_id,
                    1,
                    content,
                    aliases,
                    self.now() if valid_from is None else valid_from,
                    valid_until,
                    occurred_at,
                    domain,
                    signal,
                    declared,
                    link_aliases=not isolated,
                    importance=importance,
                    confidence=confidence,
                )
            if isolated:
                self.db.execute(
                    "INSERT INTO memory_cards(version_id,session_id,title) VALUES(?,?,?)",
                    (rowid, card_session, card_title),
                )
                self.db.execute(
                    "UPDATE memory_fts SET aliases=aliases||' '||? WHERE rowid=?",
                    (" ".join(terms(card_title)), rowid),
                )
            if related_id is not None:
                other = self.get(related_id)
                if other.workspace != workspace:
                    raise ValueError("关联记忆必须在同一范围内")
                self._edge(rowid, other.rowid, relation)
            self._source(rowid, operation, fingerprint)
            return written(
                info, self.get(memory_id, history=True), "merged" if row else "created"
            )

    def merge_source(
        self, memory_id: str, version: int, *, operation: str, domain: str = ""
    ) -> Memory:
        """A reviewed source can fill an empty category, never relabel a fact."""
        domain, _ = classify(domain, "")
        key = ("merge", self.workspace, memory_id, version)
        fingerprint = _fingerprint(*key, domain) if domain else _fingerprint(*key)
        with self.mutation("merge", operation) as info, write_transaction(self.db):
            if existing := self._existing(operation, fingerprint):
                return written(info, existing, "idempotent")
            item = self._editable(memory_id, version)
            if item.status() != "active" or item.declared:
                raise ValueError("只能合并当前有效的项目事实")
            if domain and not item.domain:
                self.db.execute(
                    "UPDATE memory_versions SET domain=? WHERE id=? AND domain=''",
                    (domain, item.rowid),
                )
                item = self.get(memory_id)
            self._source(item.rowid, operation, fingerprint)
            return written(info, item, "merged")

    def revise(
        self,
        memory_id: str,
        version: int,
        content: str,
        *,
        correction: bool = False,
        effective_at: float | None = None,
        aliases: list[str] | None = None,
        valid_until: float | None = None,
        operation: str | None = None,
        allow_global: bool = False,
        domain: str | None = None,
        signal: str = "",
        declared: bool = False,
        importance: float | None = None,
        confidence: float | None = None,
    ) -> Memory:
        validate_ratings(importance, confidence)
        _timestamp(valid_until)
        _timestamp(effective_at)
        if effective_at is not None and correction:
            raise ValueError("纠错继承原有效期，不能另设生效日期")
        operation = operation or uuid4().hex
        fingerprint = _fingerprint(
            "revise",
            self.workspace,
            memory_id,
            version,
            content,
            aliases,
            correction,
            valid_until,
            *(("effective_at", effective_at) if effective_at is not None else ()),
            *((domain, signal, declared) if domain is not None or signal else ()),
            *(
                (importance, confidence)
                if importance is not None or confidence is not None
                else ()
            ),
        )
        action = "correct" if correction else "revise"
        with self.mutation(action, operation) as info, write_transaction(self.db):
            existing = self._existing(operation, fingerprint)
            if existing:
                return written(info, existing, "idempotent")
            old = self._editable(memory_id, version, allow_global=allow_global)
            domain, signal = classify(old.domain if domain is None else domain, signal)
            if old.declared != declared or (
                declared and (not signal or content != signal)
            ):
                raise ValueError("请用 declare 修改明确声明")
            if old.archived:
                raise ValueError("请先恢复归档记忆")
            if old.closed_by in ("corrected", "superseded"):
                raise ValueError("旧版本已被替代，请核对当前记忆")
            content, aliases = _validate(
                content, old.aliases if aliases is None else aliases
            )
            start = self.now() if effective_at is None else effective_at
            if correction:
                start = old.valid_from
                if valid_until is None:
                    valid_until = old.valid_until
                self.db.execute(
                    "UPDATE memory_versions SET closed_by='corrected' WHERE id=?",
                    (old.rowid,),
                )
            else:
                if old.valid_from > self.now():
                    raise ValueError("已有尚未生效的版本，请先核对")
                if old.valid_until is not None and start >= old.valid_until:
                    raise ValueError("生效日期超出原有效期")
                if old.valid_from >= start:
                    raise ValueError("尚未生效的记忆请使用纠正")
                self.db.execute(
                    """UPDATE memory_versions SET closed_by='superseded',
                    valid_until=min(coalesce(valid_until,?),?) WHERE id=?""",
                    (start, start, old.rowid),
                )
            self.db.execute(
                "UPDATE memories SET version=version+1 WHERE id=?", (memory_id,)
            )
            card = self.db.execute(
                f"SELECT session_id FROM {self.card_sources} WHERE version_id=?",
                (old.rowid,),
            ).fetchone()
            rowid = self._insert(
                memory_id,
                version + 1,
                content,
                aliases,
                start,
                valid_until,
                old.occurred_at if correction else None,
                domain,
                signal,
                declared,
                importance=old.importance if importance is None else importance,
                confidence=confidence,
                link_aliases=not card,
            )
            # Carry only session ownership. Superseded names and quotes cannot
            # support the new text without a fresh review.
            if card:
                self.db.execute(
                    "INSERT INTO memory_cards(version_id,session_id,title) VALUES(?,?,'已修订')",
                    (rowid, card[0]),
                )
            self._source(rowid, operation, fingerprint)
            return written(
                info,
                self.get(memory_id, history=True),
                "corrected" if correction else "revised",
            )

    def rate(
        self,
        memory_id: str,
        version: int,
        *,
        importance: float | None = None,
        confidence: float | None = None,
        confirm: bool = False,
        allow_global: bool = False,
    ) -> Memory:
        """Rate one current version without changing its evidence or extending its life."""
        validate_ratings(importance, confidence)
        if type(confirm) is not bool or (
            importance is None and confidence is None and not confirm
        ):
            raise ValueError("请提供重要性、可信度或 --confirm")
        with self.mutation("rate") as info, write_transaction(self.db):
            item = self._editable(memory_id, version, allow_global=allow_global)
            now = self.now()
            if item.status(now) != "active":
                raise ValueError("仅能给当前有效版本评分或确认")
            self.db.execute(
                """UPDATE memory_versions SET importance=coalesce(?,importance),
                confidence=coalesce(?,confidence), confirmed_at=coalesce(?,confirmed_at) WHERE id=?""",
                (importance, confidence, now if confirm else None, item.rowid),
            )
            return written(info, self.get(memory_id, history=True), "rated")

    def archive(
        self,
        memory_id: str,
        version: int,
        *,
        restore: bool = False,
        allow_global: bool = False,
    ) -> None:
        action = "restore" if restore else "archive"
        with self.mutation(action) as info, new_transaction(self.db, write=True):
            item = self._editable(memory_id, version, allow_global=allow_global)
            self.db.execute(
                "UPDATE memories SET archived=? WHERE id=?",
                (int(not restore), memory_id),
            )
            if any(
                r[1] == "shelved_at"
                for r in self.db.execute("PRAGMA table_info(memory_cards)")
            ):
                self.db.execute(
                    "UPDATE memory_cards SET shelved_at=NULL,last_cited=? WHERE version_id=?",
                    (self.now() if restore else None, item.rowid),
                )
            written(info, item, "restored" if restore else "archived")

    def _erase_dependents(self, item: Memory) -> None:
        # A reviewed descendant can repeat the forgotten fact. Remove exactly its
        # derived version, retaining any later, independently edited version.
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_card_inputs'"
        ).fetchone():
            return
        rows = self.db.execute(
            """WITH RECURSIVE affected(id) AS (
            SELECT i.child FROM memory_card_inputs i JOIN memory_versions v ON v.id=i.parent WHERE v.memory_id=?
            UNION SELECT i.child FROM memory_card_inputs i JOIN affected a ON a.id=i.parent)
            SELECT v.id,v.memory_id,v.content,m.version FROM affected a
            JOIN memory_versions v ON v.id=a.id JOIN memories m ON m.id=v.memory_id
            WHERE m.workspace=? ORDER BY v.id DESC""",
            (item.id, item.workspace),
        ).fetchall()
        for rowid, key, text, latest in rows:
            self.db.execute(
                "INSERT OR IGNORE INTO memory_import_blocks VALUES (?,?)",
                (item.workspace, content_digest(text)),
            )
            self.db.execute(
                """INSERT OR IGNORE INTO memory_forgotten
                     SELECT turn_id,operation_id FROM memory_sources WHERE version_id=?""",
                (rowid,),
            )
            if latest == 1:
                self.db.execute(
                    "INSERT OR IGNORE INTO memory_import_blocks VALUES (?,?)",
                    (item.workspace, _fingerprint("id", key)),
                )
                self.db.execute("DELETE FROM memories WHERE id=?", (key,))
            else:
                self.db.execute("DELETE FROM memory_versions WHERE id=?", (rowid,))

    def forget(
        self, memory_id: str, version: int, *, allow_global: bool = False
    ) -> None:
        """Erase structured copies only. The user's transcript remains a separate record."""
        with self.mutation("forget") as info, new_transaction(self.db, write=True):
            item = self._editable(memory_id, version, allow_global=allow_global)
            self._erase_dependents(item)
            # Old exports may refer to a different version or a remapped ID.
            digests = {_fingerprint("id", memory_id)}
            digests.update(
                content_digest(text)
                for (text,) in self.db.execute(
                    "SELECT content FROM memory_versions WHERE memory_id=?",
                    (memory_id,),
                )
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO memory_import_blocks VALUES (?,?)",
                ((item.workspace, digest) for digest in digests),
            )
            self.db.execute(
                """INSERT OR IGNORE INTO memory_forgotten
                SELECT turn_id, operation_id FROM memory_sources s
                JOIN memory_versions v ON s.version_id=v.id WHERE memory_id=?""",
                (memory_id,),
            )
            self.db.execute("DELETE FROM memories WHERE id=?", (memory_id,))
            written(info, item, "forgotten")
        if isinstance(self.db, ForgetObserver):
            self.db.finish_forget()


def written(info: dict | None, item: Memory, outcome: str) -> Memory:
    """Only version metadata leaves the write path. The enclosing span reports rollback."""
    if info is not None:
        info.update(
            outcome=outcome,
            id=item.id,
            version=item.version,
            memory_kind=item.kind,
            scope="project" if item.workspace else "global",
            recorded_at=item.recorded_at,
            occurred_at=item.occurred_at,
            valid_from=item.valid_from,
            valid_until=item.valid_until,
            confirmed_at=item.confirmed_at,
        )
    return item


def _fingerprint(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
