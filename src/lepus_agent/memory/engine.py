"""Per-turn memory snapshot. No model calls or database transactions across awaits."""

import logging
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

from lepus_agent.learning.lineage import Citation, Source, cited_versions
from lepus_agent.shared.lexical import normalize, terms
from lepus_agent.shared.references import MemoryReference
from lepus_agent.tracing import Observer, Trace

from . import rerank
from .assembly import assemble
from .dialogue_index import DialogueIndex
from .grounding import detail_warning, requested_details
from .mentions import question_type
from .notes import MemoryStore
from .policy import MemoryPolicy
from .provenance import unverified_automatic
from .read_plan import ReadPlan, plan_read
from .retrieval import Recall
from .routes import Connection
from .selection import period
from .semantic import build, candidates
from .session_index import IndexPlan
from .store import AtomicStore, Clock, Memory, system_time
from .timeline import literal_pattern

logger = logging.getLogger(__name__)


class MemoryEngine:
    def __init__(
        self,
        db: sqlite3.Connection,
        home: Path,
        workspace: Path,
        turn_id: str,
        policy: MemoryPolicy,
        *,
        session_id: str | None = None,
        now: Clock = system_time,
        on_trace: Observer | Trace | None = None,
    ):
        self.policy = policy
        self.session_id = session_id
        self.home = home
        self.store = AtomicStore(db, workspace, turn_id, now=now, on_trace=on_trace)
        self.trace = self.store.trace
        self.notes = MemoryStore(home / "memories")
        self.fixed: dict[str, str] = {}
        self._plan = ReadPlan(policy)
        self.index = IndexPlan()
        self._details: frozenset[str] = frozenset()
        self._searched = False
        self._search_mismatch = False
        self._retrieved: dict[tuple[str, int], tuple[Memory, bool]] = {}

    def track(self, items: Iterable[Memory], *, search: bool = False) -> None:
        """Keep retrieval provenance in this turn only, including explicit searches."""
        for item in items:
            key = item.id, item.version
            self._retrieved[key] = (
                item,
                search or self._retrieved.get(key, (None, False))[1],
            )
            if search:
                # Keep the tool output intact. Check it against the user's
                # original question, not a possibly much broader tool query.
                self._searched = True
                if self._plan.lookup and self._plan.lookup.exclusion(item):
                    self._search_mismatch = True
                if self._details:
                    self._details = self._details.difference(terms(item.content))

    def source_versions(self) -> list[tuple[str, int, int, str, bool]]:
        """References only. A task must reload the original versions before reuse."""
        return [
            (item.id, item.version, item.latest, item.status(), searched)
            for item, searched in self._retrieved.values()
        ]

    def restore_sources(self, versions) -> None:
        restored = []
        for key, version, latest, status, searched in versions:
            item = self.store.get(key, version=version, history=True)
            if item.latest != latest or item.status() != status:
                raise ValueError("引用的记忆已变化，不能继续原任务")
            restored.append((item, searched))
        if unverified_automatic(self.store, (m for m, _ in restored)):
            raise ValueError("引用的记忆已变化，不能继续原任务")
        for item, searched in restored:
            self.track([item], search=searched)

    def citations(self, *texts: str, replay: Iterable[Source] = ()) -> list[Citation]:
        retrieved = (
            (item.id, item.version, item.content)
            for item, _ in self._retrieved.values()
        )
        return cited_versions(*texts, retrieved=retrieved, replay=replay)

    async def build_index(self, *, limit: int = 64) -> int:
        if self.policy.summaries:
            return 0
        return await build(self.store, self.home, self.policy, limit=limit)

    async def semantic_scores(self, query, *, include_raw=False):
        if self.policy.summaries:
            return {}
        return await candidates(
            self.store, self.home, query, self.policy, include_raw=include_raw
        )

    def question_evidence(self, query: str, dense=None):
        """Resolve focused tool questions without changing the turn's own read plan."""
        if (
            self.policy.summaries
            or self.policy.read == "off"
            or not 0 < len(query) <= 4000
        ):
            return None
        text = normalize(query)
        if not (
            text.endswith("?")
            or period(text) != "current"
            or question_type(text)
            or literal_pattern(text)
        ):
            return None
        policy = replace(
            self.policy,
            profiles=False,
            retrieval=replace(self.policy.retrieval, raw_recall=False),
        )
        plan = plan_read(
            self.store,
            policy,
            query,
            user="",
            source_sessions=None,
            dense=dense,
            reranked=None,
            dialogue=None,
        )
        # A direct question can still need subject filtering. Falling back to
        # a second keyword search here would bypass the plan's evidence checks.
        return assemble(self.store, plan, "", self.session_id, {})

    async def prepare_turn(
        self, prompt: str, *, dialogue: DialogueIndex | None = None
    ) -> None:
        dense = {}
        scores = {}
        if not self.policy.summaries and self.policy.read == "auto" and not dialogue:
            dense = await self.semantic_scores(prompt, include_raw=True)
            config = self.policy.retrieval
            if (
                config.rerank
                and 1 < len(prompt) <= 4000
                and not self.store.db.in_transaction
            ):
                try:
                    scores = await rerank.rank(
                        self.store,
                        self.home,
                        prompt,
                        dense,
                        config,
                        session_id=self.session_id,
                    )
                except sqlite3.OperationalError as exc:
                    logger.warning(
                        "本地重排不可用，保留原排序（%s）", type(exc).__name__
                    )
        self.prepare(prompt, dialogue=dialogue, dense=dense, reranked=scores)

    def prepare(
        self,
        prompt: str,
        *,
        source_sessions: Mapping[str, str] | None = None,
        dense: dict[int | str, float] | None = None,
        reranked: dict[int | str, float] | None = None,
        dialogue: DialogueIndex | None = None,
    ) -> None:
        self.invalidate()
        self.fixed.clear()
        if self.policy.read != "auto":
            return
        with self.trace.span("memory.fixed"):
            for target in ("user", "memory"):
                text = self.notes.read(target, bounded=True)
                if text:
                    self.fixed[target] = text
        try:
            if self.policy.summaries:
                self.index = IndexPlan.prepare(
                    self.store.db,
                    self.store.workspace,
                    prompt,
                    self.session_id,
                    self.policy.retrieval.max_sources,
                    profiles=self.policy.profiles,
                )
                self.planned.extend(
                    ref.metadata() for ref in self._summary_references()
                )
                return
            self._plan = plan_read(
                self.store,
                self.policy,
                prompt,
                user=self.fixed.get("user", ""),
                source_sessions=source_sessions,
                dense=dense,
                reranked=reranked,
                dialogue=dialogue,
            )
            if self._plan.words:
                self._details = requested_details(prompt)
        except sqlite3.OperationalError:
            logger.warning("记忆检索暂不可用，跳过本轮自动召回")
            self.invalidate()

    @property
    def planned(self) -> list[dict]:
        return self._plan.planned

    @property
    def snapshot(self) -> Recall:
        return self._plan.snapshot

    @property
    def previous(self) -> dict[str, Memory]:
        return self._plan.previous

    @property
    def paths(self) -> tuple[Connection, ...]:
        return self._plan.paths

    @property
    def profile_ids(self) -> list[str]:
        return self._plan.profile_ids

    def current_paths(self) -> tuple[Connection, ...]:
        return self._plan.current_paths(self.store)

    def select_path(self, path: Connection) -> None:
        self._plan.select_path(path, trace=bool(self.trace))

    def invalidate(self) -> None:
        """Discard the current question, preserving earlier tool citations and notes."""
        self.planned.clear()  # The loop may still hold this list.
        self._plan = ReadPlan(self.policy)
        self.index = IndexPlan()
        self._details = frozenset()
        self._searched = False
        self._search_mismatch = False

    def references(self) -> list[str]:
        """Legacy plain-text interface."""
        return [ref.content for ref in self.context_references()]

    def _summary_references(self) -> list[MemoryReference]:
        return self.index.references(
            self.store.db, self.store.workspace, profiles=self.policy.profiles
        )

    def context_references(self) -> list[MemoryReference]:
        if self.policy.read != "auto":
            return []
        with self.trace.span("memory.references") as info:
            user = self.notes.read("user", bounded=True)
            result = [
                MemoryReference(
                    f"## {self.notes.targets[key][0]}\n{text}", "fixed", key=key
                )
                for key, text in self.fixed.items()
                if text
                == (user if key == "user" else self.notes.read(key, bounded=True))
            ]
            if self.policy.summaries:
                try:
                    result.extend(self._summary_references())
                except sqlite3.OperationalError:
                    info["fallback"] = "unavailable"
                    logger.warning("会话摘要暂不可用，跳过本轮摘要")
                if self.trace:
                    info["strategy"] = "summaries"
                    info["selected"] = [ref.metadata() for ref in result]
                return result
            if self._plan.needs_review:
                try:
                    current = assemble(
                        self.store, self._plan, user, self.session_id, info
                    )
                    self.track(current.items.values())
                    result.extend(current.references)
                except sqlite3.OperationalError:
                    info["fallback"] = "unavailable"
                    logger.warning("记忆复核失败，跳过本轮结构化记忆")
            if self._search_mismatch:
                result.append(
                    MemoryReference(
                        "本轮搜索包含其他主体、编号或属性的记录。记录仍有效不代表它能证明所问属性。"
                        "没有其他依据时，直接说明无法确认该属性，不重复搜索，勿将无关值列为答案。",
                        "fixed",
                        key="search_mismatch",
                    )
                )
            if self._plan.recommend and any(ref.sources for ref in result):
                result.append(
                    MemoryReference(
                        "推荐时优先依据用户本人的偏好、限制和经历，勿把助手以前的建议当作用户偏好。"
                        "可据此提出新的建议并说明理由，区分建议与历史事实，缺失的个人情况不要臆测。",
                        "fixed",
                        key="recommendation",
                    )
                )
            if warning := detail_warning(
                self._details, result, searched=self._searched
            ):
                result.append(warning)
            if self.trace:
                if "raw" not in info:
                    reason = "protected_context" if self._plan.words else "no_terms"
                    if not self.policy.retrieval.raw_recall:
                        reason = "disabled"
                    info["raw"] = {
                        "skipped": info.get("fallback", reason),
                        "candidates": [],
                    }
                info["selected"] = [ref.metadata() for ref in result]
            return result
