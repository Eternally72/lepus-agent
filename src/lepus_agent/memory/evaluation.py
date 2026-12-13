"""Reproducible retrieval checks on fictional facts in a fresh in-memory database."""

import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter, time

from lepus_agent.provider.base import ModelProvider, TextMessage

from .history import SessionHistory
from .retrieval import recall
from .store import AtomicStore, Memory

_MODES = (
    "empty",
    "bm25",
    "bm25+ppr",
    "bm25+life",
    "bm25+ppr+life",
    "auto+life",
    "auto+ppr+life",
)


@dataclass(frozen=True)
class Case:
    name: str
    query: str
    expected: tuple[Memory, ...]
    at: float | None = None
    answer: str | None = None


def _corpus(store: AtomicStore) -> tuple[list[Case], str]:
    """Build through real write paths, including corrections and graph edges."""
    now = time()
    root = store.record("北辰石桥无法通行。", kind="event")
    route = store.record(
        "中转车辆绕行东线。", kind="event", related_id=root.id, relation="caused_by"
    )
    station = store.record(
        "青栎站调整接驳安排。",
        kind="decision",
        related_id=route.id,
        relation="caused_by",
    )
    supplier = store.record("原纸供应延迟。", kind="event")
    book = store.record(
        "星野刊物延后发行。", related_id=supplier.id, relation="caused_by"
    )
    current = store.record("桐湾展台计划在蓝厅集合。", kind="plan")
    for room in ("紫", "黄", "绿"):
        # Imported old plans can arrive after the current one. Make only
        # their recorded dates old, preserving the adversarial insertion order.
        start = now - 120 * 86400
        item = store.record(
            f"桐湾展台计划在{room}厅集合。", kind="plan", valid_from=start
        )
        with store.db:
            store.db.execute(
                "UPDATE memory_versions SET recorded_at=valid_from WHERE id=?",
                (item.rowid,),
            )
    critical = store.record("海棠巡检检查水温。", importance=1)
    for task in ("门窗", "照明", "风扇"):
        store.record(f"海棠巡检检查{task}。", importance=0.1)
    reliable = store.record("银杏仓库在东区。", confidence=0.95)
    store.record("银杏仓库在西区。", confidence=0.1)
    old = store.record("青瓦目录采用纸本。", valid_from=now - 20 * 86400)
    new = store.revise(old.id, 1, "青瓦目录采用电子版。")
    mistake = store.record("云舟工位为南座。")
    corrected = store.revise(mistake.id, 1, "云舟工位为北座。", correction=True)
    code = store.record("石榴活动手册。", aliases=["M-81.2"])
    shared = store.record("边城使用法语。", global_scope=True)
    expired = store.record("松果临时入口。", valid_from=1, valid_until=2)
    archived = store.record("桃源旧库。")
    store.archive(archived.id, 1)
    forgotten = store.record("雾谷活动日。")
    store.forget(forgotten.id, 1)
    other = AtomicStore(store.db, Path(store.workspace) / "other", "foreign")
    foreign = other.record("青栎站私有说明。", importance=1)
    # Simulate bad legacy links to verify visibility at every graph hop.
    with store.db:
        for hidden in (foreign, expired):
            store.db.execute(
                "INSERT INTO memory_edges VALUES(?,?,?,?)",
                (station.rowid, hidden.rowid, "supports", 0.8),
            )
    return [
        Case(
            "two_hops",
            "青栎站调整接驳是因为哪座桥被封闭？只回答桥名。",
            (station, route, root),
            answer="北辰石桥",
        ),
        Case("one_hop", "星野刊物", (book, supplier)),
        Case(
            "plan",
            "桐湾展台现在计划在哪个厅集合？只回答厅名。",
            (current,),
            answer="蓝厅",
        ),
        Case("importance", "海棠巡检", (critical,)),
        Case("confidence", "银杏仓库", (reliable,)),
        Case("current", "青瓦目录", (new,)),
        Case("past", "青瓦目录", (old,), at=now - 86400),
        Case("corrected", "云舟工位", (corrected,)),
        Case("alias", "m-81.2", (code,)),
        Case("global", "边城使用法语", (shared,)),
        Case("expired", "松果临时入口", ()),
        Case("archived", "桃源旧库", ()),
        Case("forgotten", "雾谷活动日", ()),
        Case("foreign", "私有说明", ()),
        Case("missing", "不存在的编号", ()),
    ], forgotten.id


@dataclass
class Metrics:
    mode: str
    recall: float
    top1: float
    noise: float
    multihop: float
    temporal: float
    false_hits: int
    foreign: int
    forgotten: int
    p95_ms: float
    mean_bytes: float
    misses: list[str]


@dataclass(frozen=True)
class Answer:
    mode: str
    case: str
    correct: bool


@dataclass
class Evaluation:
    k: int
    cases: int
    metrics: list[Metrics]
    answers: list[Answer]

    @property
    def isolated(self) -> bool:
        # An unrelated hit is a quality error. Separately verify the identity
        # of every result so a leak always stops the optional model requests.
        return all(not (m.foreign or m.forgotten) for m in self.metrics)

    def describe(self) -> str:
        lines = [
            f"离线检索 · {self.cases} 个虚构问题 · K={self.k}",
            "模式             Recall@K   Top1   无关占比  多跳完整  时序正确  空查误中  P95(ms)  平均字节",
        ]
        for m in self.metrics:
            lines.append(
                f"{m.mode:<16} {m.recall:7.1%} {m.top1:7.1%} {m.noise:8.1%} {m.multihop:8.1%} {m.temporal:8.1%} {m.false_hits:8d} {m.p95_ms:8.2f} {m.mean_bytes:8.0f}"
            )
        lines.append(
            f"跨项目 {sum(m.foreign for m in self.metrics)} · 已遗忘 {sum(m.forgotten for m in self.metrics)}"
        )
        for answer in self.answers:
            lines.append(
                f"模型问答 · {answer.mode} · {answer.case} · {'正确' if answer.correct else '未命中'}"
            )
        return "\n".join(lines)


def _measure(
    store: AtomicStore, cases: list[Case], forgotten: str, mode: str, k: int
) -> tuple[Metrics, list[tuple[Case, str]]]:
    prompts = []
    latencies = []
    misses = []
    recall_sum = 0.0
    positives = first = total = irrelevant = foreign = erased = false_hits = volume = 0
    paths = []
    temporal = []
    for case in cases:
        start = perf_counter()
        hits = (
            ()
            if mode == "empty"
            else recall(
                store,
                case.query,
                at=case.at,
                graph="+ppr" in mode,
                lifecycle="+life" in mode,
                automatic=mode.startswith("auto"),
                limit=k,
            ).hits
        )
        latencies.append((perf_counter() - start) * 1000)
        expected = {m.rowid for m in case.expected}
        actual = {h.memory.rowid for h in hits}
        total += len(hits)
        irrelevant += len(actual - expected)
        foreign += sum(h.memory.workspace not in ("", store.workspace) for h in hits)
        erased += sum(h.memory.id == forgotten for h in hits)
        if expected:
            positives += 1
            recall_sum += len(expected & actual) / len(expected)
            first += bool(hits and hits[0].memory.rowid in expected)
            if not expected <= actual:
                misses.append(case.name)
            if len(expected) > 1:
                paths.append(expected <= actual)
            if case.name in ("past", "current", "corrected"):
                temporal.append(expected == actual)
        else:
            false_hits += bool(hits)
            if hits:
                misses.append(case.name)
        refs = "\n".join(h.reference() for h in hits)
        volume += len(refs.encode())
        if case.answer is not None:
            prompts.append((case, refs))
    metrics = Metrics(
        mode,
        recall_sum / positives,
        first / positives,
        irrelevant / total if total else 0,
        sum(paths) / len(paths),
        sum(temporal) / len(temporal),
        false_hits,
        foreign,
        erased,
        sorted(latencies)[math.ceil(0.95 * len(cases)) - 1],
        volume / len(cases),
        misses,
    )
    return metrics, prompts


async def evaluate(k: int = 3, provider: ModelProvider | None = None) -> Evaluation:
    """No profile, previous messages, tools, project files or user data enter this test."""
    if type(k) is not int or not 1 <= k <= 20:
        raise ValueError("K 必须在 1 到 20 之间")
    checks = []
    with closing(sqlite3.connect(":memory:")) as db:
        SessionHistory(db, "synthetic")
        store = AtomicStore(db, Path("fixture"), "seed")
        cases, forgotten = _corpus(store)
        report = Evaluation(k, len(cases), [], [])
        for mode in _MODES:
            metrics, prompts = _measure(store, cases, forgotten, mode, k)
            report.metrics.append(metrics)
            if mode in ("bm25", "bm25+ppr+life"):
                checks.extend((mode, case, refs) for case, refs in prompts)
    if provider and report.isolated:
        for mode, case, refs in checks:
            result = await provider.complete(
                [
                    TextMessage(
                        "system",
                        "根据下列虚构记录回答，优先采用无需复核的记录。只给名称，证据不足时只说未知。\n"
                        + refs,
                    ),
                    TextMessage("user", case.query),
                ],
                tools=(),
            )
            answer = (result.content or "").strip().rstrip("。.")
            report.answers.append(
                Answer(mode, case.name, not result.tool_calls and answer == case.answer)
            )
    return report
