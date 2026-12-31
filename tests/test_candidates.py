"""Session consolidation and review against a real, isolated SQLite database."""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.scope = {"home": self.home, "workspace": self.work}
        self.policy = api.MemoryPolicy(write="review")
        self.model = Mock(
            complete=AsyncMock(return_value=api.AssistantMessage("已收到"))
        )
        self.prompt = "青禾决定采用 uv 管理依赖。"
        self.card = {
            "title": "依赖管理",
            "summary": self.prompt,
            "kind": "decision",
            "entities": [{"type": "project", "name": "青禾"}],
            "sources": [1],
        }

    async def enqueue(self):
        await api.run_agent(
            self.prompt,
            self.model,
            **self.scope,
            session_id="daily",
            memory_policy=self.policy,
        )
        self.model.complete.assert_awaited_once()
        self.assertFalse(self.pending())
        self.assertEqual(
            (await api.session_memory(policy=self.policy, **self.scope)).unprocessed, 1
        )

    def pending(self):
        return api.pending(self.db, self.work, self.policy)

    def decide(self, item, approve=True):
        return api.decide(self.db, self.work, self.policy, item.id, approve=approve)

    async def process(self, response=None):
        text = (
            response if response is not None else json.dumps({"episodes": [self.card]})
        )
        self.model.complete.return_value = api.AssistantMessage(text)
        await api.consolidate_memory(self.model, **self.scope, policy=self.policy)

    def test_migration_retires_only_unapproved_links_and_lookup_hashes(self):
        from tests.legacy import schema_at

        previous = self.work / "previous"
        with schema_at(58), api.open_state(previous) as db, db:
            store = api.AtomicStore(db, self.work, "source")
            fact = store.record("青禾交付记录", domain="开发")
            event = store.record("青禾已发版", related_id=fact.id)
            db.execute(
                "INSERT INTO memory_claims VALUES (?, 'slot', 'hash')", (fact.rowid,)
            )
            db.execute(
                """INSERT INTO turns(session_id,turn_id,workspace,messages)
                   VALUES ('earlier','source',?,'[]')""",
                (str(self.work),),
            )
            db.executemany(
                """INSERT INTO memory_candidates(id,turn_id,fingerprint,created_at,topics)
                   VALUES (?,'source',?,0,'["青禾"]')""",
                [("a", "1"), ("b", "2")],
            )
            db.execute(
                "INSERT INTO memory_link_proposals VALUES ('p','a','b','same_entity')"
            )

        with api.open_state(previous) as db:
            store = api.AtomicStore(db, self.work, "inspect")
            self.assertEqual(store.get(fact.id), fact)
            self.assertEqual(store.get(event.id), event)
            self.assertEqual(store.sources(fact), ["source"])
            self.assertTrue(db.execute("SELECT 1 FROM memory_edges").fetchone())
            self.assertEqual(
                db.execute(
                    "SELECT count(entity_names) FROM memory_candidates"
                ).fetchone(),
                (2,),
            )
            self.assertFalse(api.pending(db, self.work, self.policy))
            self.assertFalse(
                db.execute("""SELECT 1 FROM sqlite_master WHERE name IN (
                'memory_claims','memory_link_proposals','reject_candidate_links','versions_by_domain')""").fetchone()
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    async def test_review_is_durable_and_atomic(self):
        await self.enqueue()
        await self.process()
        [item] = self.pending()
        self.assertEqual(item.evidence, self.prompt)
        self.assertFalse(
            (await api.session_memory(policy=self.policy, **self.scope)).sessions
        )
        self.db.execute("""CREATE TRIGGER fail_publish BEFORE INSERT ON memory_cards
            BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.decide(item)
        self.assertEqual(self.pending(), [item])
        self.assertFalse(self.db.execute("SELECT 1 FROM memories").fetchone())
        self.db.execute("DROP TRIGGER fail_publish")
        memory = self.decide(item)
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute(
                    """SELECT c.session_id,c.title,v.content,s.turn_id
                FROM memory_cards c JOIN memory_versions v ON v.id=c.version_id
                JOIN memory_spans s ON s.version_id=v.id WHERE v.memory_id=?""",
                    (memory.id,),
                ).fetchone(),
                ("daily", "依赖管理", self.prompt, item.turn_id),
            )
        view = await api.session_memory(policy=self.policy, **self.scope)
        [session] = view.sessions
        [card] = session.cards
        self.assertEqual(card.memory.id, memory.id)
        self.assertEqual(card.evidence[0].quote, self.prompt)
        self.assertFalse(view.connections or view.profiles)
        self.assertFalse(self.pending())

    async def test_rejection_clears_text_and_cannot_be_replayed(self):
        await self.enqueue()
        await self.process()
        [item] = self.pending()
        self.assertIsNone(self.decide(item, False))
        with self.assertRaises(ValueError):
            self.decide(item)
        self.assertEqual(
            self.db.execute(
                """SELECT status,content,evidence,proposal,review_digest
            FROM memory_candidates WHERE id=?""",
                (item.id,),
            ).fetchone(),
            ("rejected", None, None, None, None),
        )
        self.assertFalse(
            (await api.session_memory(policy=self.policy, **self.scope)).sessions
        )

    async def test_superseded_proposals_cannot_queue_jump_or_promote(self):
        await self.enqueue()
        await self.process()
        [item] = self.pending()
        # A former schema allowed pending entries without session evidence.
        self.db.executemany(
            """INSERT INTO memory_candidates
           (id,turn_id,fingerprint,content,created_at,proposal) VALUES (?,?,?,'unbound',1,?)""",
            [
                (f"unused-{i}", item.turn_id, str(i), None if i % 2 else "{}")
                for i in range(105)
            ],
        )
        self.assertEqual(self.pending(), [item])
        with self.assertRaises(ValueError):
            api.decide(self.db, self.work, self.policy, "unused-1", approve=True)
        self.decide(item)
        self.assertFalse(self.pending())
        self.assertFalse(
            (await api.session_memory(policy=self.policy, **self.scope)).notes
        )

    async def test_missing_digest_cannot_become_approved_evidence(self):
        await self.enqueue()
        await self.process()
        [item] = self.pending()
        self.db.execute(
            "UPDATE memory_candidates SET review_digest=NULL WHERE id=?", (item.id,)
        )
        with self.assertRaisesRegex(ValueError, "校验"):
            self.decide(item)
        self.decide(item, False)

    async def test_exactly_one_json_block_is_allowed(self):
        await self.enqueue()
        await self.process(
            "```json" + "\n" + json.dumps({"episodes": [self.card]}) + "\n```"
        )
        [item] = self.pending()
        self.assertEqual(item.evidence, self.prompt)

    async def test_invalid_response_leaves_original_queued_without_inline_retry(self):
        await self.enqueue()
        with self.assertRaises(ValueError):
            await self.process('result: {"episodes":[]}')
        self.assertEqual(self.model.complete.await_count, 2)
        self.assertFalse(self.pending())
        self.assertEqual(
            (await api.session_memory(policy=self.policy, **self.scope)).unprocessed, 1
        )
