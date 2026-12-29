"""Offline paraphrase fallback for approved project procedures."""

import asyncio
import json
import logging
from hashlib import sha256
from pathlib import Path

from lepus_agent.shared.embedding import REVISION, encoder

from .edits import rule_parts
from .loader import parse_skill
from .retrieval import SkillMatch
from .store import SkillRegistry

logger = logging.getLogger(__name__)
_latest = None
type Lesson = tuple[tuple[str, ...], str]


def _view(lesson: Lesson) -> str:
    topics, source = lesson
    try:
        doc = parse_skill(source)
        steps = [rule_parts(r)[1] for r in doc.rules if r.kind == "step"]
    except ValueError:
        return ""
    return "\n".join([*topics, *steps])[:512] if steps else ""


def _vectors(model, directory: Path, lessons: list[Lesson]):
    """Keep a single immutable snapshot. No raw text, query or permission is cached."""
    global _latest
    key = (directory, sha256(json.dumps(lessons).encode()).digest())
    previous = _latest
    if previous and previous[0] == key:
        return previous[1]
    # Filter malformed snapshots without shifting the indices of their neighbors.
    views = {i: view for i, lesson in enumerate(lessons) if (view := _view(lesson))}
    if not views:
        return None
    vectors, owners = model.encode(list(views.values()))
    indices = list(views)
    matrix = vectors, [indices[i] for i in owners]
    _latest = (key, matrix)
    return matrix


def _cosines(directory: Path, query: str, lessons: list[Lesson]) -> list[float]:
    import numpy as np

    model = encoder(directory)
    matrix = _vectors(model, directory, lessons)
    scores = np.full(len(lessons), -1.0)
    if matrix is None:
        return scores.tolist()
    questions, _ = model.encode([query])
    vectors, owners = matrix
    # The encoder groups windows by length rather than by document.
    np.maximum.at(scores, owners, (vectors @ questions.T).max(axis=1))
    return scores.tolist()


async def related_lessons(registry: SkillRegistry, query: str) -> list[SkillMatch]:
    directory = registry.home / "models" / REVISION
    if (
        registry.db.in_transaction
        or not directory.is_dir()
        or not 2 <= len(query) <= 512
    ):
        return []
    items = []
    lessons = []
    for item, source in registry.lessons():
        items.append(item)
        lessons.append((item.categories, source))
    if not items:
        return []
    try:
        scores = await asyncio.to_thread(_cosines, directory.resolve(), query, lessons)
    except Exception as exc:  # noqa: BLE001 - backend-specific failures are optional
        logger.warning("跳过技能语义匹配（%s）", type(exc).__name__)
        return []
    # Never a direct activation. The caller rechecks each version and its
    # required permissions before exposing at most three summaries.
    return sorted(
        (
            SkillMatch(item, score, "semantic", False, item.categories[0])
            for item, score in zip(items, scores, strict=True)
            if 0.45 <= score <= 1.001
        ),
        key=lambda match: -match.score,
    )
