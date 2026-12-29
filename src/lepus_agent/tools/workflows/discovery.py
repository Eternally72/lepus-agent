"""Index successful read sequences by reference. Resolve live evidence before use."""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from lepus_agent.application.migrations import validate_home
from lepus_agent.learning.workflows import checked, observed_reads, samples
from lepus_agent.shared.lexical import normalize, query_terms
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction, write_transaction

from .steps import WorkflowStep


@dataclass(frozen=True)
class WorkflowSuggestion:
    code: str
    tasks: tuple[int, ...]
    steps: tuple[WorkflowStep, ...] = field(repr=False)


def _keys(project: str, text: str) -> set[int]:
    # Lookup only. Hash collisions cannot authorize a selection or a write.
    return {
        int.from_bytes(sha256(f"{project}\0{t}".encode()).digest()[:8], signed=True)
        for t in (normalize(text), *query_terms(text))
        if t
    }


def _literals(steps: tuple[WorkflowStep, ...]):
    for step in steps:
        for value in json.loads(step.arguments).values():
            if isinstance(value, str) and len(value) > 1:
                yield normalize(value)


def observe(db: sqlite3.Connection, workspace: Path, turn_id: str) -> None:
    """Never scan older tasks on opt-in. Missing or ambiguous evidence is ineligible."""
    project = str(workspace.resolve())
    with write_transaction(db):
        row = observed_reads(db, project, turn_id)
        if row is None:
            return
        task, steps, digest, source = row
        added = db.execute(
            """INSERT INTO workflow_samples(task,workspace,digest,binding)
            VALUES(?,?,?,?) ON CONFLICT(task) DO NOTHING""",
            (task, project, digest, source.binding()),
        )
        if added.rowcount and schema_version(db) >= 63:
            terms = _keys(project, source.source.text)
            for literal in _literals(steps):
                terms.update(_keys(project, literal))
            db.executemany(
                "INSERT INTO workflow_terms VALUES(?,?)", ((task, t) for t in terms)
            )


def _patterns(db: sqlite3.Connection, project: str, prompt: str | None):
    if prompt and schema_version(db) >= 63:
        # Term 0 denotes older, unindexed samples. Match them on read only.
        keys = json.dumps([0, *_keys(project, prompt)])
        return db.execute(
            """SELECT s.digest,count(DISTINCT k.term) AS hits FROM workflow_terms k
               JOIN workflow_samples s USING(task)
               WHERE k.term IN (SELECT value FROM json_each(?)) AND s.workspace=?
               AND EXISTS (SELECT 1 FROM workflow_samples a WHERE a.workspace=s.workspace
                           AND a.digest=s.digest AND a.task!=s.task)
               AND NOT EXISTS (SELECT 1 FROM workflow_candidates c
                           WHERE c.workspace=s.workspace AND c.digest=s.digest)
               GROUP BY s.digest ORDER BY hits DESC,max(s.task) DESC""",
            (keys, project),
        )
    return db.execute(
        """SELECT digest,0 FROM workflow_samples s WHERE workspace=?
           AND NOT EXISTS (SELECT 1 FROM workflow_candidates c
                WHERE c.workspace=s.workspace AND c.digest=s.digest)
           GROUP BY digest HAVING count(*)>=2 ORDER BY max(task) DESC""",
        (project,),
    )


def suggestions(
    db: sqlite3.Connection,
    project: str,
    *,
    prompt: str | None = None,
    permitted: Callable[[WorkflowSuggestion], bool] | None = None,
) -> list[WorkflowSuggestion]:
    """Project the most recent distinct examples. Do not suggest a reviewed pattern again."""
    if schema_version(db) < 62:
        return []
    query = normalize(prompt or "")
    words = set(query_terms(query))
    result = []
    exact = []
    best = None
    for digest, hits in _patterns(db, project, prompt):
        if best is not None and hits < best:
            break
        tasks = {}
        match = prompt is None
        direct = False
        for task, binding, identity in samples(db, project, digest):
            if identity in tasks:
                continue
            try:
                source, valid = checked(db, project, task, digest, binding)
            except ValueError, TypeError, KeyError, RecursionError:
                continue
            steps = valid
            tasks[source.task_id] = (task, binding)
            if query and not direct:
                earlier = source.source.text
                direct = query == normalize(earlier) or any(
                    v in query for v in _literals(steps)
                )
                shared = words & set(query_terms(earlier))
                match = match or len(shared) >= 2 or any(len(t) >= 5 for t in shared)
            if len(tasks) >= 8:
                break
        if len(tasks) >= 2 and (match or direct):
            evidence = sorted(tasks.values())
            code = sha256(json.dumps([project, digest, evidence]).encode()).hexdigest()[
                :16
            ]
            item = WorkflowSuggestion(code, tuple(n for n, _ in evidence), steps)
            if permitted is not None and not permitted(item):
                continue
            if direct:
                best = hits
                exact.append(item)
            else:
                result.append(item)
    return exact or result


def suggest_workflows(*, home: Path, workspace: Path) -> list[WorkflowSuggestion]:
    """Inspect repeated demonstrations locally without creating or executing anything."""
    validate_home(home)
    with open_readonly(home) as db:
        if db is None:
            return []
        with new_transaction(db, write=False):
            return suggestions(db, str(workspace.resolve()))
