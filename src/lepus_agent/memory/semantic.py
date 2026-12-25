"""Version-bound local vectors. Revalidate candidates in the final SQLite snapshot."""

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import write_transaction

from . import raw
from .dialogue import exploratory
from .embedding import REVISION, Encoder
from .identifiers import IDENTIFIER
from .lexical import card_ranks, fused_order
from .routing import ReadFocus
from .store import COLUMNS, TABLES

logger = logging.getLogger(__name__)
RAW_INDEX = REVISION + ":passages-v1"
CARD_INDEX = REVISION + ":topics-v1"
_SENTENCES = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])|\n+")
_PASSAGE_FLOOR = 0.45


@lru_cache(maxsize=2)
def _encoder(path):
    return Encoder(path)


def _passages(text):
    """Small, bounded search views only. The cited source stays intact."""
    if len(text) < 60:
        return ()
    parts = [
        s.strip()
        for s in _SENTENCES.split(text)
        if 12 <= len(s.strip()) <= min(256, len(text) * 0.85)
    ]
    if len(parts) > 3:
        parts = [parts[0], parts[len(parts) // 2], parts[-1]]
    return tuple(dict.fromkeys(parts))


def _card_views(title, content):
    """Append the title and at most eight distinct sentences to a long card."""
    if len(content) < 256 or not title or title in {"用户指定", "已修订"}:
        return ()
    parts = (s.strip() for s in _SENTENCES.split(content))
    passages = dict.fromkeys(s for s in parts if 22 <= len(s) <= 320 and s != title)
    return (title, *list(passages)[:8])


def _append_views(encoder, ready, batch):
    """Keep just the first window of each hint, in its original input order."""
    import numpy as np

    texts = [text for _, parts in batch for text in parts]
    if not texts:
        return
    extra, indices = encoder.encode(texts)
    _, first = np.unique(indices, return_index=True)
    offset = 0
    for key, parts in batch:
        end = offset + len(parts)
        ready[key] = np.vstack((ready[key], extra[first[offset:end]].astype("<f4")))
        offset = end


def _score(directory, query, rows, views, advice):
    import numpy as np

    encoder = _encoder(directory)
    missing = []
    ready = {}
    for key, text, _, blob in rows:
        if blob:
            ready[key] = np.frombuffer(blob, dtype="<f4").reshape(-1, 384)
        else:
            missing.append((key, text))
    for start in range(0, len(missing), 32):
        batch = missing[start : start + 32]
        vectors, owners = encoder.encode([text for _, text in batch])
        owners = np.asarray(owners)
        for i, (key, _) in enumerate(batch):
            ready[key] = vectors[owners == i].astype("<f4")
        _append_views(
            encoder, ready, [(k, _passages(t)) for k, t in batch if isinstance(k, str)]
        )
    # A maintenance pass can append views to a valid legacy matrix without
    # re-encoding the original windows. Never batch them with those windows.
    pending = [
        (key, digest) for key, _, digest, blob in rows if query is None or not blob
    ]
    for start in range(0, len(pending), 32):
        batch = pending[start : start + 32]
        _append_views(encoder, ready, [(k, views[k]) for k, _ in batch if k in views])
    inserts = [
        (
            key,
            RAW_INDEX if isinstance(key, str) else CARD_INDEX,
            digest,
            ready[key].tobytes(),
        )
        for key, digest in pending
    ]
    if query is None:
        return inserts, {}
    q, _ = encoder.encode([query])
    scores = {}
    for key, matrix in ready.items():
        end = len(matrix) - len(views.get(key, ()))
        values = matrix @ q.T
        score = float(values[:end].max())
        if advice and key in views:
            # A sentence lacks the context of a title or a complete card.
            # Require a strong match and count the source only once.
            score = max(score, float(values[end].max()))
            passage = float(values[end + 1 :].max(initial=-1))
            if passage >= _PASSAGE_FLOOR:
                score = max(score, passage)
        scores[key] = score
    return inserts, scores


async def candidates(store, home: Path, query: str, policy, *, include_raw=False):
    if not isinstance(query, str) or not 2 <= len(query) <= 4000:
        return {}
    scores, _ = await _run(
        store, home, policy, query=query, limit=4, include_raw=include_raw
    )
    return scores


async def build(store, home, policy, *, limit=64):
    if policy.write == "off" or policy.read != "auto":
        return 0
    if type(limit) is not int or not 1 <= limit <= 1024:
        raise ValueError("索引批量应为 1 到 1024")
    _, added = await _run(
        store, home, policy, query=None, limit=limit, include_raw=True
    )
    return added


async def _run(store, home: Path, policy, *, query, limit, include_raw):
    directory = home / "models" / REVISION
    if (
        policy.architecture != "session"
        or policy.read == "off"
        or not policy.retrieval.semantic
        or not directory.is_dir()
        or store.db.in_transaction
    ):
        return {}, 0
    try:
        where, params = store.view().predicate()
        snapshot = store.db.execute("PRAGMA data_version").fetchone()
        rows = []
        identities = {}
        views = {}
        missing = 0
        for key, mid, title, content, details, model, old, blob in store.db.execute(
            f"""
             SELECT v.id,m.id,c.title,v.content,c.details,b.model,b.digest,b.vectors FROM {TABLES}
             JOIN memory_cards c ON c.version_id=v.id
             LEFT JOIN memory_embeddings b ON b.version_id=v.id AND b.model IN (?,?)
             WHERE {where} AND m.workspace=? ORDER BY v.id DESC""",
            (REVISION, CARD_INDEX, *params, store.workspace),
        ):
            fields = " ".join(json.loads(details).values())
            text = f"{title}\n{content}\n{fields}".strip()
            digest = hashlib.sha256(text.encode()).hexdigest()
            parts = _card_views(title, content)
            if (
                old != digest
                or not blob
                or len(blob) % 1536
                or (model == CARD_INDEX and len(blob) <= len(parts) * 1536)
            ):
                blob = None
            if not blob or (query is None and model == REVISION):
                if missing >= limit:
                    continue
                missing += 1
            elif query is None:
                continue
            elif model == REVISION:
                parts = ()  # Legacy full-text search remains available until maintenance.
            if parts:
                views[key] = parts
            identities[key] = mid
            rows.append((key, text, digest, blob))
        # Card versions are integer keys. Turn IDs are strings and never reach
        # card ranking or the explicit memory_search tool.
        if include_raw and policy.retrieval.raw_recall and policy.read == "auto":
            rows.extend(
                raw.vector_rows(store, RAW_INDEX, limit - missing, build=query is None)
            )
        if not rows:
            return {}, 0
        advice = False
        if views and query and exploratory(query):
            normalized = normalize(query)
            focus = ReadFocus.parse(normalized, store.now())
            advice = not (focus.focused or focus.asset or IDENTIFIER.search(normalized))
        try:
            inserts, scores = await asyncio.to_thread(
                _score, directory.resolve(), query, rows, views, advice
            )
        except Exception as exc:  # noqa: BLE001 - native runtime errors have vendor-specific classes
            logger.warning(
                "MiniLM 暂不可用，本轮仅用词法检索（%s）", type(exc).__name__
            )
            return {}, 0
        if snapshot != store.db.execute("PRAGMA data_version").fetchone():
            return {}, 0
        if inserts and policy.write != "off":
            with write_transaction(store.db):
                store.db.executemany(
                    """INSERT OR REPLACE INTO memory_embeddings
                  SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM memory_versions WHERE id=? AND memory_id=?)""",
                    (
                        (*row, row[0], identities[row[0]])
                        for row in inserts
                        if row[0] in identities
                    ),
                )
                if any(isinstance(row[0], str) for row in inserts):
                    store.db.executemany(
                        """UPDATE memory_raw SET model=?,vectors=?
                           WHERE turn_id=? AND workspace=? AND digest=?""",
                        (
                            (model, blob, key, store.workspace, digest)
                            for key, model, digest, blob in inserts
                            if isinstance(key, str)
                        ),
                    )
        return scores, len(inserts)
    except ImportError, OSError, sqlite3.Error, ValueError, RuntimeError:
        logger.warning("本地语义索引不可用，本轮只用词法检索")
        return {}, 0


def fuse(store, view, direct, lexical, scores, config, info, *, advice):
    """Recheck both lists in one snapshot, then apply a single candidate budget."""
    limit = config.candidate_limit
    floor = config.semantic_floor(advice=advice)
    if info is not None:
        info["semantic_floor"] = floor
    valid = {key: s for key, s in scores.items() if 0 < s <= 1.001}
    top = sorted(
        (key for key, s in valid.items() if s >= floor),
        key=lambda k: (-scores[k], -k),
    )
    if not top and not advice:
        return direct, {}
    # IDs are hints only. The view can change while the CPU encoder runs.
    where, params = view.predicate()
    visible = {
        r[0]: store.memory(r)
        for r in store.db.execute(
            f"""SELECT {COLUMNS} FROM json_each(?) candidate
            JOIN ({TABLES}) ON v.id=candidate.value
            WHERE {where} ORDER BY candidate.key LIMIT ?""",
            (json.dumps(top), *params, limit),
        )
    }
    accepted = {key: i for i, key in enumerate(visible, 1)}
    records = {m.rowid: m for m in direct} | visible
    if advice:
        # A weak similarity can support an existing text match without
        # admitting a new record. Do not give a full vote for mere overlap.
        def weight(key):
            text = 1 / (10 + lexical[key]) if key in lexical else 0
            vector = max(0, valid.get(key, 0) - 0.25) / 3
            return text + vector

        order = sorted(records, key=weight, reverse=True)
    else:
        order = fused_order(lexical, accepted, vector_weight=0.95)
    if info is not None:
        info.update(
            semantic_candidates=len(accepted),
            semantic_added=len(records) - len(lexical),
        )
        info["pruned"].extend(
            card_ranks(records[k], lexical, accepted.get(k), "candidate_limit")
            for k in order[limit:]
        )
    return [records[k] for k in order[:limit]], accepted


def needs_index(db, workspace, home, now, *, raw_recall=True):
    if (
        not (home / "models" / REVISION).is_dir()
        or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_embeddings'"
        ).fetchone()
    ):
        return False
    if (
        raw_recall
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_raw'").fetchone()
        and db.execute(
            """SELECT 1 FROM memory_raw WHERE workspace=? AND stated_at<=?
            AND (model IS NOT ? OR vectors IS NULL) LIMIT 1""",
            (str(workspace), now, RAW_INDEX),
        ).fetchone()
    ):
        return True
    return (
        db.execute(
            f"""SELECT 1 FROM {TABLES} JOIN memory_cards c ON c.version_id=v.id
      WHERE m.workspace=? AND m.archived=0 AND v.closed_by IS NULL AND v.valid_from<=?
        AND (v.valid_until IS NULL OR v.valid_until>?)
        AND NOT EXISTS(SELECT 1 FROM memory_embeddings WHERE version_id=v.id AND model=?) LIMIT 1""",
            (str(workspace), now, now, CARD_INDEX),
        ).fetchone()
        is not None
    )
