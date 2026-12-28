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

    async def test_bridge_uses_the_requested_role_and_rechecks_the_exact_mention(self):
        lin, tang = ("person", "林舟"), ("person", "唐枫")
        seed = "林舟和唐枫一起参与青禾项目，负责人是林舟，文档由唐枫维护。"
        await self.record("team", seed, ("project", "青禾"), tang, lin)
        await self.record("lead", "林舟的办公室在银帆楼。", lin, ("place", "银帆楼"))
        await self.record("docs", "唐枫的办公室在明珠楼。", tang, ("place", "明珠楼"))
        query = "青禾项目的负责人在哪栋楼办公？"
        for question, want, reject in [
            (query, "银帆楼", "明珠楼"),
            ("青禾项目维护文档的人在哪栋楼办公？", "明珠楼", "银帆楼"),
        ]:
            sent = await self.ask(question, recall_limit=1)
            self.assertIn(seed, sent)
            self.assertIn(want, sent)
            self.assertNotIn(reject, sent)
        self.assertNotIn("银帆楼", await self.ask(query, graph=False, recall_limit=1))
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "check", self.policy, now=self.clock
            )
            engine.prepare(query)
            [path] = engine.paths
            first = path.members[0]
            self.assertIn("银帆楼", str(engine.references()))
            api.disconnect(engine.store, first.id, first.version, *lin)
            self.assertNotIn("银帆楼", str(engine.references()))

    async def test_a_shared_card_does_not_assert_a_relationship(self):
        await self.record(
            "grouped",
            ["书舟项目本周启动。", "丁悦负责隔壁小组。"],
            ("project", "书舟"),
            ("person", "丁悦"),
        )
        await self.record(
            "another",
            "丁悦的办公室在南岸大厦。",
            ("person", "丁悦"),
            ("place", "南岸大厦"),
        )
        sent = await self.ask("书舟项目的负责人在哪栋楼办公？", recall_limit=1)
        self.assertIn("书舟项目", sent)
        self.assertNotIn("南岸大厦", sent)

    async def test_only_the_supported_statement_can_join_a_chain(self):
        project, person = ("project", "青帆"), ("person", "陈舟")
        await self.record("team", "青帆项目由陈舟负责。", project, person)
        await self.record(
            "office",
            "陈舟的办公室设在秋池楼。我的朋友搬去了南岛。",
            person,
            ("place", "秋池楼"),
            ("place", "南岛"),
        )
        sent = await self.ask("青帆项目负责人在哪里办公？", recall_limit=1)
        self.assertIn("秋池楼", sent)
        self.assertNotIn("南岛", sent)

    async def test_a_meeting_location_does_not_complete_an_office_question(self):
        await self.record(
            "meeting",
            "我在星桥和林舟一起讨论了青禾项目。",
            ("place", "星桥"),
            ("project", "青禾"),
            ("person", "林舟"),
        )
        await self.record(
            "visit", "林舟上周去了沙湾。", ("person", "林舟"), ("place", "沙湾")
        )
        await self.record(
            "office", "林舟的办公室在银帆楼。", ("person", "林舟"), ("place", "银帆楼")
        )
        for limit in (1, 8):
            sent = await self.ask(
                "和我讨论青禾项目的人在哪栋楼办公？", recall_limit=limit
            )
            self.assertIn("讨论了青禾项目", sent)
            self.assertIn("银帆楼", sent)
            self.assertNotIn("沙湾", sent)
        self.assertNotIn(
            "银帆楼", await self.ask("我在哪里讨论了青禾项目？", recall_limit=1)
        )

    async def test_popular_pivot_finds_older_specific_evidence(self):
        person = ("person", "许航")
        await self.record(
            "team", "青帆项目的负责人是许航。", person, ("project", "青帆")
        )
        await self.record("work", "许航的办公室在红枫楼。", person, ("place", "红枫楼"))
        for i in range(18):
            await self.record(f"other-{i}", f"许航买了第{i + 1}张电影票。", person)
        question = "青帆项目负责人在哪栋楼办公？"
        sent = await self.ask(question, recall_limit=1, candidate_limit=5)
        self.assertIn("青帆项目", sent)
        self.assertIn("红枫楼", sent)
        self.assertNotIn("电影票", sent)
        limited = await self.ask(question, recall_limit=1, graph_max_sources=1)
        self.assertNotIn("红枫楼", limited)

    async def test_two_hops_can_follow_a_named_place_without_importing_its_neighbours(
        self,
    ):
        await self.record(
            "team", "青禾项目的负责人是林舟。", ("project", "青禾"), ("person", "林舟")
        )
        await self.record(
            "office", "林舟的办公室在银帆楼。", ("person", "林舟"), ("place", "银帆楼")
        )
        await self.record(
            "site",
            "银帆楼由澄州公司管理。",
            ("place", "银帆楼"),
            ("organization", "澄州公司"),
        )
        await self.record(
            "shop",
            "银帆楼附近有湾岛书店。",
            ("place", "银帆楼"),
            ("organization", "湾岛书店"),
        )
        query = "青禾项目负责人的办公楼由哪个公司管理？"
        sent = await self.ask(query, recall_limit=1)
        for fact in ("青禾项目的负责人", "林舟的办公室", "澄州公司"):
            self.assertIn(fact, sent)
        self.assertNotIn("湾岛书店", sent)
        self.assertNotIn(
            "澄州公司", await self.ask(query, recall_limit=1, graph_hops=1)
        )
        self.assertNotIn(
            "澄州公司", await self.ask(query, recall_limit=1, max_sources=2)
        )

    async def test_two_distinct_office_claims_require_clarification_without_losing_the_lead(
        self,
    ):
        person = ("person", "陈舟")
        seed = "青帆项目的负责人是陈舟。"
        await self.record("lead", seed, ("project", "青帆"), person)
        await self.record(
            "office", "陈舟的办公室在春林楼。", person, ("place", "春林楼")
        )
        await self.record("other", "陈舟在南屏楼办公。", person, ("place", "南屏楼"))
        sent = await self.ask("青帆项目负责人的办公室在哪？", recall_limit=1)
        self.assertIn(seed, sent)
        self.assertIn("无法唯一核实", sent)
        self.assertNotIn("春林楼", sent)
        self.assertNotIn("南屏楼", sent)

    async def test_within_session_chain_stays_in_l0(self):
        lead = ("person", "田溪")
        await self.record("team", "浦湾项目由田溪负责。", lead, ("project", "浦湾"))
        await self.record(
            "team", "田溪在船厂路办公。", lead, ("place", "船厂路"), sources=[2]
        )
        query = "浦湾项目负责人的办公地点在哪里？"
        policy = api.MemoryPolicy(retrieval=api.RetrievalConfig(recall_limit=1))
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "read", policy, now=self.clock
            )
            engine.prepare(query)
            requests = engine.context_references()
            [chain] = [r for r in requests if len(r.sources) == 2]
            self.assertEqual(chain.level, "L0")
            self.assertIn("船厂路", chain.content)
            self.assertNotIn("跨会话", chain.content)
        self.assertFalse((await self.view()).connections)

    async def test_a_speculative_chain_cannot_replace_a_more_specific_direct_quote(
        self,
    ):
        lina, jo = ("person", "Lina"), ("person", "Jo")
        await self.record("care", "Lina got her vaccine at the north campus.", lina)
        await self.record("weekend", "Lina and Jo went birdwatching.", lina, jo)
        await self.record("home", "Jo lives in Boston.", jo, ("place", "Boston"))
        sent = await self.ask("Where did Lina get her vaccine?")
        self.assertIn("north campus", sent)
        self.assertNotIn("Boston", sent)
        self.assertNotIn("birdwatching", sent)

    async def test_explicit_designators_do_not_create_parallel_names(self):
        await self.record(
            "site",
            "我在月港给松风项目办了《牧歌》读书会。",
            ("project", "松风项目"),
            ("project", "松风"),
            ("work", "《牧歌》"),
            ("person", "我"),
            ("place", "月港"),
            ("person", "我的朋友"),
            location="月港",
        )
        await self.record(
            "other", "松风项目的第二次读书会定在周末。", ("project", "松风")
        )
        view = await self.view()
        [card] = view.sessions[0].cards
        self.assertEqual(
            set(card.entities),
            {("project", "松风"), ("work", "牧歌"), ("place", "月港")},
        )
        self.assertEqual(
            [(c.kind, c.name) for c in view.connections], [("project", "松风")]
        )
        sent = await self.ask("总结松风项目的进展", recall_limit=1)
        self.assertIn("月港", sent)
        self.assertIn("周末", sent)
