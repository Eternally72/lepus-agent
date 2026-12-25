"""Local joint query/passage scoring. Only ranks visible, versioned candidates."""

import asyncio
import hashlib
from functools import lru_cache
from itertools import zip_longest
from math import isfinite
from pathlib import Path

from lepus_agent.shared.lexical import normalize, query_terms
from lepus_agent.storage.transaction import new_transaction

from . import raw
from .dialogue import exploratory
from .identifiers import IDENTIFIER
from .privacy import declined
from .retrieval import card_pool
from .routing import ReadFocus
from .selection import disputed_versions

MODEL = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
REVISION = "1427fd652930e4ba29e8149678df786c240d8825"
WEIGHTS = "onnx/model_quint8_avx2.onnx"
FILES = {
    WEIGHTS: "6c2513767fb63d008a4377bef7a7a3555433d9436342bb53e35a3a72ffc52d4b",
    "tokenizer.json": "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626",
}
MAX_PAIRS = 64
BATCH = 8
WINDOW = 160


@lru_cache(maxsize=1)
def _load(directory: Path):
    for name, expected in FILES.items():
        with (directory / name).open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                raise ValueError("重排模型文件校验失败")
    import onnxruntime as ort
    from tokenizers import Tokenizer

    ort.disable_telemetry_events()
    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.no_padding()
    tokenizer.enable_truncation(max_length=WINDOW)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    session = ort.InferenceSession(
        str(directory / WEIGHTS), options, providers=["CPUExecutionProvider"]
    )
    return tokenizer, session


def score(directory: Path, query: str, texts: list[str]) -> list[float]:
    """Return raw logits in input order. Only this synchronous adapter runs off-thread."""
    tokenizer, session = _load(directory)
    import numpy as np

    pairs = tokenizer.encode_batch([(query, text) for text in texts])
    order = sorted(range(len(pairs)), key=lambda i: len(pairs[i].ids))
    result = [0.0] * len(pairs)
    for offset in range(0, len(order), BATCH):
        batch = order[offset : offset + BATCH]
        width = max(len(pairs[i].ids) for i in batch)
        ids = np.full(
            (len(batch), width), tokenizer.token_to_id("<pad>"), dtype=np.int64
        )
        mask = np.zeros_like(ids)
        for row, i in enumerate(batch):
            seq = pairs[i].ids
            ids[row, : len(seq)] = seq
            mask[row, : len(seq)] = 1
        logits = session.run(["logits"], {"input_ids": ids, "attention_mask": mask})[0]
        for i, value in zip(batch, logits.reshape(-1), strict=True):
            result[i] = float(value)
    return result


def _pool(cards, questions, limit):
    """Alternate the two recall lists up to one scoring budget. Deduplicate by text."""
    pool = {}
    seen = set()
    for pair in zip_longest(cards, questions):
        for item in pair:
            if item is None:
                continue
            key, text = item
            body = normalize(text)
            if body not in seen:
                pool[key] = text
                seen.add(body)
            if len(pool) >= limit:
                return pool
    return pool


def merge(hits, questions, scores, query):
    """Protect exact titles and declared facts. Break equal scores by original rank."""
    bodies = {normalize(h.memory.content) for h in hits}
    choices = [
        q
        for q in questions
        if q.source.turn_id in scores and normalize(q.source.text) not in bodies
    ]

    def priority(item):
        if isinstance(item, raw.Question):
            return scores[item.source.turn_id]
        m = item.memory
        if m.declared or query in m.aliases:
            return float("inf")
        return scores.get(m.rowid, float("-inf"))

    return sorted([*hits, *choices], key=priority, reverse=True)


async def rank(store, home, prompt, dense, config, *, session_id):
    directory = home / "models" / REVISION
    with store.trace.span("memory.rerank", scored=0) as info:
        if not directory.is_dir():
            info["skipped"] = "model_missing"
            return {}
        query = normalize(prompt)
        focus = ReadFocus.parse(query, store.now())
        if (
            focus.focused
            or focus.asset
            or IDENTIFIER.search(prompt)
            or config.diversity_enabled
            or declined(query)
            or not query_terms(query)
        ):
            info["skipped"] = "protected_query"
            return {}

        with new_transaction(store.db, write=False):
            stamp = (
                store.db.execute("PRAGMA data_version").fetchone(),
                store.db.total_changes,
            )
            cards, _, _ = card_pool(
                store,
                prompt,
                store.view(),
                config,
                {k: v for k, v in dense.items() if isinstance(k, int)},
                advice=exploratory(prompt),
            )
            disputed = disputed_versions(store, cards)
            questions = []
            if config.raw_recall and not disputed:
                questions = raw.shortlist(
                    store,
                    query,
                    session_id,
                    config,
                    {k: v for k, v in dense.items() if isinstance(k, str)},
                    set(query_terms(query)),
                    joint=True,
                )
            pool = _pool(
                (
                    (m.rowid, m.content)
                    for m in cards
                    if not m.declared and (m.id, m.version) not in disputed
                ),
                ((q.source.turn_id, q.source.text) for q in questions),
                min(config.candidate_limit, MAX_PAIRS),
            )
            info["questions"] = sum(isinstance(key, str) for key in pool)
        if len(pool) < 2:
            info["skipped"] = "too_few"
            return {}
        info["pairs"] = len(pool)
        try:
            async with asyncio.timeout(5):
                values = await asyncio.to_thread(
                    score, directory.resolve(), prompt, list(pool.values())
                )
        except TimeoutError:
            info["skipped"] = "timeout"
            return {}
        except Exception as exc:  # noqa: BLE001 - provider-specific native errors
            info.update(skipped="unavailable", error_type=type(exc).__name__)
            return {}
        if (
            not isinstance(values, list)
            or len(values) != len(pool)
            or not all(type(v) in (float, int) and isfinite(v) for v in values)
        ):
            info["skipped"] = "invalid_scores"
            return {}
        if stamp != (
            store.db.execute("PRAGMA data_version").fetchone(),
            store.db.total_changes,
        ):
            info["skipped"] = "changed"
            return {}
        info["scored"] = len(pool)
        return dict(zip(pool, values, strict=True))
