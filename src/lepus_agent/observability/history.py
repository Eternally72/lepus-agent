"""One short write after the session closes. Browsing never opens a session."""

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from time import time

from lepus_agent.application.migrations import validate_home
from lepus_agent.storage.database import open_database, open_readonly
from lepus_agent.storage.transaction import write_transaction
from lepus_agent.tasks.verification import LABELS
from lepus_agent.tracing import Observer, TraceEvent

from .pricing import ModelPrice
from .scope import scope_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunSummary:
    number: int
    run_id: str
    turn_id: str
    started_at: float
    status: str
    committed: bool
    elapsed_ms: float
    answer_latency_ms: float | None


def _save(
    home: Path,
    workspace: Path,
    session_id: str,
    started_at: float,
    spans: list[TraceEvent],
) -> None:
    root = spans[-1]
    validate_home(home)
    project = scope_key(str(workspace.resolve()))
    with open_database(home) as db:
        db.execute("PRAGMA busy_timeout=50")
        with write_transaction(db):
            db.execute(
                """INSERT INTO diagnostic_runs
                (workspace_key, session_key, run_id, turn_id, started_at, status,
                 committed, elapsed_ms, answer_latency_ms) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    project,
                    scope_key(session_id),
                    root.run_id,
                    root.turn_id,
                    started_at,
                    root.status,
                    root.data["committed"],
                    root.elapsed_ms,
                    root.data.get("answer_latency_ms"),
                ),
            )
            db.executemany(
                """INSERT INTO diagnostic_spans
                (run_id,span_id,parent_id,step,kind,status,elapsed_ms,data)
                VALUES (?,?,?,?,?,?,?,?)""",
                (
                    (
                        s.run_id,
                        s.span_id,
                        s.parent_id,
                        s.step,
                        s.kind,
                        s.status,
                        s.elapsed_ms,
                        json.dumps(s.data, allow_nan=False),
                    )
                    for s in spans
                ),
            )
            db.execute(
                """DELETE FROM diagnostic_runs WHERE number IN (
                   SELECT number FROM diagnostic_runs WHERE workspace_key=?
                   ORDER BY number DESC LIMIT -1 OFFSET 1000)""",
                (project,),
            )


def _public_data(event: TraceEvent, price: ModelPrice | None) -> dict:
    """Only copy explicitly allowed metrics. The full callback is never serialized."""
    raw = event.data
    if event.kind == "turn.step":
        data = {}
        if raw.get("loop_period") in (1, 2):
            data["loop_period"] = raw["loop_period"]
        if raw.get("verification") in LABELS:
            data["verification"] = raw["verification"]
        if raw.get("answer_adjusted") is True:
            data["answer_adjusted"] = True
        return data
    if event.kind == "budget.reserve":
        return {k: raw[k] for k in ("tokens", "blocked") if k in raw}
    if event.kind == "context.prepare":
        data = {
            k: raw[k]
            for k in ("window", "output_reserve", "remaining", "replayed_turns")
            if type(raw.get(k)) is int
        }
        for name in ("estimated_bytes", "estimated_tokens"):
            if name in raw:
                costs = raw[name]
                data[name] = {
                    k: costs[k]
                    for k in (
                        "system",
                        "tools",
                        "framing",
                        "history",
                        "summary",
                        "memory",
                        "current",
                        "boundary",
                    )
                    if type(costs.get(k)) is int
                }
        for name in ("injected", "dropped", "not_evaluated", "truncated_tool_calls"):
            data[name + "_count"] = len(raw.get(name, ()))
        if raw.get("summary_failed") is True:
            data["summary_failed"] = True
        return data
    if event.kind == "agent.total":
        return {k: raw[k] for k in ("committed", "answer_latency_ms") if k in raw}
    if event.kind == "tool.execute":
        return {
            "name": raw.get("registered_name", "unknown"),
            **{k: raw[k] for k in ("outcome", "reason", "approval_ms") if k in raw},
        }
    if event.kind == "model.request":
        metrics = (
            "request",
            "usage_reported",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_tokens",
            "timeout",
        )
        data = {
            "purpose": raw["purpose"],
            **{k: raw[k] for k in metrics if type(raw.get(k)) in (bool, int)},
        }
        if price and raw.get("model") == price.model:
            data["rates_cny"] = price.rates
            if "input_tokens" in data and "output_tokens" in data:
                estimate = price.estimate(
                    data["input_tokens"],
                    data["output_tokens"],
                    data.get("cached_tokens"),
                )
                if estimate is not None:
                    data["estimated_cny"] = str(estimate)
        return data
    return {}


def recording(
    home: Path,
    workspace: Path,
    session_id: str,
    observer: Observer | None,
    price: ModelPrice | None,
) -> Observer:
    started_at = time()
    spans = []

    def receive(event: TraceEvent) -> None:
        try:
            spans.append(replace(event, data=_public_data(event, price)))
            if event.kind == "agent.total" and event.turn_id:
                _save(home, workspace, session_id, started_at, spans)
        except Exception:  # noqa: BLE001 - diagnostics must not suppress the live subscriber
            logger.warning("未能保存运行诊断")
        if observer is not None:
            observer(event)

    return receive


@contextmanager
def _browse(home: Path) -> Iterator[sqlite3.Connection | None]:
    validate_home(home)
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostic_runs'"
            ).fetchone()
        ):
            yield None
        else:
            yield db


def list_runs(
    *, home: Path, workspace: Path, limit: int = 10, session_id: str | None = None
) -> list[RunSummary]:
    """Most recently recorded first, within one project."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("记录数量应为 1～1000")
    with _browse(home) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT number, run_id, turn_id, started_at, status, committed,
                elapsed_ms, answer_latency_ms FROM diagnostic_runs
                WHERE workspace_key=:project AND (:session IS NULL OR session_key=:session)
                ORDER BY number DESC LIMIT :amount""",
            {
                "project": scope_key(str(workspace.resolve())),
                "amount": limit,
                "session": scope_key(session_id) if session_id is not None else None,
            },
        )
        return [RunSummary(*row[:5], bool(row[5]), *row[6:]) for row in rows]


def read_run(*, home: Path, workspace: Path, number: int) -> list[TraceEvent]:
    """Reconstruct start order from span IDs, without replaying any actions."""
    with _browse(home) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT kind, run_id, turn_id, step, span_id, parent_id,
               s.elapsed_ms, s.status, data FROM diagnostic_runs r
               JOIN diagnostic_spans s USING(run_id)
               WHERE r.workspace_key=? AND r.number=? ORDER BY span_id""",
            (scope_key(str(workspace.resolve())), number),
        )
        return [TraceEvent(*row[:-1], json.loads(row[-1])) for row in rows]


@dataclass(frozen=True)
class UsageSummary:
    purpose: str
    requests: int
    reported: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_tokens: int | None
    cache_reported: int
    estimated_cny: Decimal | None
    priced: int


class _SumCNY:
    """Keep small per-call estimates exact instead of coercing them to SQLite REAL."""

    def __init__(self):
        self.total = Decimal(0)

    def step(self, amount: str | None):
        if amount is not None:
            self.total += Decimal(amount)

    def finalize(self) -> str:
        return str(self.total)


def usage_summary(
    *,
    home: Path,
    workspace: Path,
    number: int | None = None,
    session_id: str | None = None,
) -> list[UsageSummary]:
    """Sum reported counts only. SQL sum preserves NULL when all calls lack usage."""
    with _browse(home) as db:
        if db is None:
            return []
        db.create_aggregate("sum_cny", 1, _SumCNY)
        rows = db.execute(
            """SELECT json_extract(data,'$.purpose') AS purpose, count(*),
               count(json_extract(data,'$.total_tokens')),
               sum(json_extract(data,'$.input_tokens')),
               sum(json_extract(data,'$.output_tokens')),
               sum(json_extract(data,'$.total_tokens')),
               sum(json_extract(data,'$.cached_tokens')),
               count(json_extract(data,'$.cached_tokens')),
               sum_cny(json_extract(data,'$.estimated_cny')),
               count(json_extract(data,'$.estimated_cny'))
               FROM diagnostic_runs JOIN diagnostic_spans USING(run_id)
               WHERE workspace_key=:workspace AND kind='model.request'
                 AND (:number IS NULL OR number=:number)
                 AND (:session IS NULL OR session_key=:session)
               GROUP BY purpose ORDER BY purpose""",
            {
                "workspace": scope_key(str(workspace.resolve())),
                "number": number,
                "session": scope_key(session_id) if session_id is not None else None,
            },
        )
        return [
            UsageSummary(*row[:-2], Decimal(row[-2]) if row[-1] else None, row[-1])
            for row in rows
        ]
