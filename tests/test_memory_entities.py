"""Entity provenance and actual request context across reopened session databases."""

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class EntityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.scope = {"home": self.home, "workspace": self.root}
        self.model = Mock(complete=AsyncMock())
        self.policy = api.MemoryPolicy(write="auto")
        self.now = 1800000000.0

    def clock(self):
        return self.now

    async def say(self, text, sid, policy):
        self.model.complete.return_value = api.AssistantMessage("收到")
        await api.run_agent(
            text,
            self.model,
            session_id=sid,
            now=self.clock,
            memory_policy=policy,
            **self.scope,
        )
        messages = self.model.complete.await_args.args[0]
        return messages[0].content

    async def record(self, sid, text, *entities, **fields):
        quotes = [text] if isinstance(text, str) else text
        self.now += 60
        for quote in quotes:
            await self.say(quote, sid, self.policy)
        card = {
            "kind": "fact",
            "title": "记录",
            "summary": quotes[-1],
            "sources": list(range(1, len(quotes) + 1)),
            "entities": [{"type": k, "name": n} for k, n in entities],
            **fields,
        }
        self.model.complete.return_value = api.AssistantMessage(
            json.dumps({"episodes": [card]}, ensure_ascii=False)
        )
        count = await api.consolidate_memory(
            self.model, **self.scope, policy=self.policy, now=self.clock
        )
        self.assertEqual(count, 1)

    async def view(self):
        return await api.session_memory(
            **self.scope, policy=self.policy, now=self.clock
        )

    async def test_only_each_original_statement_names_its_entities(self):
        await self.record(
            "work",
            [
                "林舟是织云项目的负责人。",
                "我去了南馆。",
                "如果林舟去北馆，也许会迟到。",
            ],
            ("project", "织云"),
            ("person", "林舟"),
            ("place", "北馆"),
            ("place", "南馆"),
            roles=["fact", "fact", "hypothesis"],
        )
        state = await self.view()
        [card] = state.sessions[0].cards
        self.assertEqual(
            [set(s.entities) for s in card.evidence],
            [{("person", "林舟"), ("project", "织云")}, {("place", "南馆")}, set()],
        )
        report = state.describe("episodes", show_ids=False)
        self.assertIn("人物 林舟", report)
        self.assertIn("地点 南馆", report)
        self.assertNotIn("地点 北馆", report)
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_mentions").fetchone(), (3,)
            )
            store = api.AtomicStore(db, self.root, "edit", now=self.clock)
            api.disconnect(store, card.memory.id, 1, "person", "林舟")
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_mentions").fetchone(), (2,)
            )
            store.forget(card.memory.id, 1)
            self.assertFalse(db.execute("SELECT 1 FROM memory_mentions").fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_migration_only_indexes_original_cited_names(self):
        from tests.legacy import schema_at

        quote = "我在滨港演出。"
        body = quote + "我还去过海州。"
        with schema_at(59), api.open_state(self.home) as db, db:
            store = api.AtomicStore(db, self.root, "original", now=self.clock)
            item = store.record("演出", card_session="show")
            db.execute(
                """INSERT INTO turns(session_id,turn_id,workspace,messages)
                   VALUES ('show','original',?,?)""",
                (str(self.root), json.dumps([{"role": "user", "content": body}])),
            )
            db.execute(
                """INSERT INTO memory_spans(version_id,turn_id,start,stop,digest,stated_at)
                   VALUES (?,'original',0,?,?,?)""",
                (
                    item.rowid,
                    len(quote),
                    hashlib.sha256(quote.encode()).hexdigest(),
                    self.now,
                ),
            )
            db.executemany(
                "INSERT INTO memory_entities VALUES(?,'place',?)",
                [(item.rowid, name) for name in ["滨港", "海州"]],
            )
        before = await self.view()
        [card] = before.sessions[0].cards
        self.assertEqual(card.entities, (("place", "滨港"),))
        self.assertNotIn("海州", before.describe("episodes"))
        for _ in range(2):
            with api.open_state(self.home) as db:
                self.assertEqual(
                    db.execute("SELECT kind,name FROM memory_mentions").fetchall(),
                    [("place", "滨港")],
                )
                self.assertEqual(
                    db.execute("PRAGMA integrity_check").fetchone(), ("ok",)
                )
            self.assertEqual(before, await self.view())

    async def ask(self, text, *, graph="auto", **options):
        policy = api.MemoryPolicy(
            write="off", graph=graph, retrieval=api.RetrievalConfig(**options)
        )
        return await self.say(text, f"query-{self.model.complete.await_count}", policy)

    async def test_name_only_is_not_a_topic_but_a_broad_request_keeps_variety(self):
        person = ("person", "林舟")
        await self.record("work", "林舟的办公室在银帆楼。", person, ("place", "银帆楼"))
        await self.record("music", "林舟报名了钢琴课。", person)
        await self.record("walk", "林舟今天在江堤散步。", person, ("place", "江堤"))
        for mode, limit in [("auto", 1), ("auto", 8), (False, 8)]:
            with self.subTest(mode=mode, limit=limit):
                sent = await self.ask(
                    "林舟的办公室在哪栋楼？", graph=mode, recall_limit=limit
                )
                self.assertIn("银帆楼", sent)
                self.assertNotIn("钢琴课", sent)
                self.assertNotIn("江堤", sent)
        broad = await self.ask("回顾林舟的近况", recall_limit=1)
        for text in ("银帆楼", "钢琴课", "江堤"):
            self.assertIn(text, broad)
