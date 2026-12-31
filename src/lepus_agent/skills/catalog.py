"""Opt-in local search over enabled, user-authored project skill summaries."""

import asyncio
import logging
import math
from heapq import nlargest
from itertools import batched
from pathlib import Path
from struct import Struct

from lepus_agent.shared import embedding
from lepus_agent.storage.transaction import new_transaction, write_transaction

from .retrieval import SkillMatch
from .store import SkillInfo, SkillRegistry

logger = logging.getLogger(__name__)
_ENCODING = "description-1:" + embedding.REVISION
_VECTOR = Struct("<384f")
_SCOPE = "skill_id IN (SELECT id FROM skills WHERE workspace=?)"


def _description(item: SkillInfo) -> str:
    return " ".join(
        (
            item.name.replace("-", " "),
            item.description,
            *item.aliases,
            *item.local_aliases,
        )
    )[:512]


def _encode(directory: Path, texts: list[str]) -> list[bytes]:
    model = embedding.encoder(directory)
    result = []
    for batch in batched(texts, 64):
        vectors, owners = model.encode(list(batch))
        # The encoder sorts windows by length, so output order is not item order.
        parts = [[] for _ in batch]
        for row, owner in zip(vectors, owners, strict=True):
            parts[owner].append(row)
        for windows in parts:
            values = [math.fsum(col) for col in zip(*windows, strict=True)]
            norm = math.hypot(*values)
            if not math.isfinite(norm) or not norm:
                raise ValueError("无效的技能向量")
            result.append(_VECTOR.pack(*(x / norm for x in values)))
    return result


def _eligible(registry: SkillRegistry) -> list[SkillInfo]:
    return [
        i
        for i in registry.list()
        if i.workspace == registry.workspace
        and i.origin == "user"
        and i.status == "ready"
    ]


async def index_skill_descriptions(
    registry: SkillRegistry, *, clear: bool = False
) -> int:
    """Build outside a transaction, then publish one consistent project snapshot."""
    db = registry.db
    if clear:
        with write_transaction(db):
            return db.execute(
                "DELETE FROM skill_description_vectors WHERE " + _SCOPE,
                (registry.workspace,),
            ).rowcount
    if db.in_transaction:
        raise ValueError("建立技能索引前请结束当前事务")
    items = _eligible(registry)
    indexed = {
        row[0]
        for row in db.execute(
            "SELECT skill_id FROM skill_description_vectors WHERE encoding=? AND "
            + _SCOPE,
            (_ENCODING, registry.workspace),
        )
    }
    missing = [i for i in items if i.id not in indexed]
    if not missing:
        return len(items)
    try:
        vectors = await asyncio.to_thread(
            _encode,
            registry.home / "models" / embedding.REVISION,
            [_description(i) for i in missing],
        )
    except Exception as exc:
        raise ValueError(
            "无法建立技能索引，请检查本地 MiniLM 文件和 semantic 依赖"
        ) from exc
    with write_transaction(db):
        if _eligible(registry) != items:
            raise ValueError("索引期间技能已变更，请重新运行")
        db.executemany(
            """INSERT OR REPLACE INTO skill_description_vectors(skill_id,version,encoding,vector)
            VALUES(?,?,?,?)""",
            (
                (item.id, item.version, _ENCODING, v)
                for item, v in zip(missing, vectors, strict=True)
            ),
        )
    return len(items)


async def related_description(registry: SkillRegistry, query: str) -> list[SkillMatch]:
    """A weak or ambiguous result cannot offer a choice, let alone activate it."""
    db = registry.db
    directory = registry.home / "models" / embedding.REVISION
    if db.in_transaction or not directory.is_dir() or not 2 <= len(query) <= 512:
        return []
    sql = f"""SELECT s.id, e.vector FROM skill_description_vectors e
        JOIN skills s ON s.id=e.skill_id AND s.version=e.version
        WHERE e.encoding=? AND s.workspace=? AND s.origin='user' AND s.enabled=1
          AND s.status='ready' AND NOT {registry.hold_expression}"""
    params = (_ENCODING, registry.workspace)
    if db.execute(sql + " LIMIT 1", params).fetchone() is None:
        return []
    try:
        [packed] = await asyncio.to_thread(_encode, directory, [query])
    except Exception as exc:  # noqa: BLE001 - local vectors are optional
        logger.warning("跳过技能简介匹配（%s）", type(exc).__name__)
        return []
    # Re-read the eligible set *after* inference, including concurrent revocations.
    target = _VECTOR.unpack(packed)
    if db.in_transaction:
        return []
    with new_transaction(db, write=False):
        ranked = nlargest(
            2,
            (
                (math.sumprod(_VECTOR.unpack(blob), target), ident)
                for ident, blob in db.execute(sql, params)
            ),
        )
        if not ranked:
            return []
        score, ident = ranked[0]
        margin = score - ranked[1][0] if len(ranked) > 1 else 1.0
        if not (0.55 <= score <= 1.001 and margin >= 0.05):
            return []
        return [SkillMatch(registry.get(ident), score, "semantic", False)]
