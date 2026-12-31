"""Entity provenance and actual request context across reopened session databases."""

import hashlib
import json

from lepus_agent import api
from tests.session_case import SessionCase


class EntityTests(SessionCase):
    async def test_an_immediate_retraction_cannot_be_cut_off_a_role_assignment(self):
        await self.record(
            "role",
            "锦溪项目的负责人是韩菱。刚才那句说错了。",
            ("project", "锦溪"),
            ("person", "韩菱"),
        )
        await self.record(
            "office", "韩菱的办公室在银杏楼。", ("person", "韩菱"), ("place", "银杏楼")
        )
        [role] = [
            s.cards[0] for s in (await self.view()).sessions if s.session_id == "role"
        ]
        self.assertFalse(any(s.relation for s in role.evidence[0].statements()))
        sent = await self.ask("锦溪项目的负责人在哪里办公？", recall_limit=1)
        self.assertNotIn("银杏楼", sent)
        if "韩菱" in sent:
            self.assertIn("说错了", sent)

    async def test_a_matching_terminal_property_needs_a_matching_role(self):
        editor = ("person", "金芙")
        await self.record("role", "金羽项目的策划是金芙。", ("project", "金羽"), editor)
        await self.record(
            "office", "金芙的工作室在石林路。", editor, ("place", "石林路")
        )
        for limit in (1, 8):
            for role in ("策划", "主编"):
                question = f"金羽项目的{role}的工作室在哪里？"
                with self.subTest(role=role, limit=limit):
                    self.assertEqual(
                        "石林路" in await self.ask(question, recall_limit=limit),
                        role == "策划",
                    )

    async def test_an_unindexed_project_can_only_start_at_the_exact_quoted_role(self):
        lead = ("person", "彭佳")
        await self.record("roles", "云栈项目的校对员是彭佳。", lead)
        await self.record("studio", "彭佳的工作室在兰塘楼。", lead, ("place", "兰塘楼"))
        card = (await self.view()).sessions[0].cards[0].memory
        with api.open_state(self.home) as db, db:
            # Reproduce an older extractor which labelled only the person.
            db.execute(
                "DELETE FROM memory_entities WHERE version_id=? AND kind='project'",
                (card.rowid,),
            )
            db.execute(
                "UPDATE memory_spans SET parts=NULL WHERE version_id=?", (card.rowid,)
            )
        q = "云栈项目的校对员的工作室在哪里？"
        self.assertIn("兰塘楼", await self.ask(q, recall_limit=1))
        for other in ("云栈项目的编辑的工作室在哪里？", "云栈的校对员的工作室在哪里？"):
            self.assertNotIn("兰塘楼", await self.ask(other, recall_limit=1))
        self.assertEqual((await self.view()).sessions[0].cards[0].entities, (lead,))
        with api.open_state(self.home) as db:
            api.disconnect(
                api.AtomicStore(db, self.root, "cut", now=self.clock),
                card.id,
                card.version,
                *lead,
            )
        self.assertNotIn("兰塘楼", await self.ask(q, recall_limit=1))

    async def test_detaching_an_indexed_project_disables_the_chain(self):
        await self.record("role", "水月项目的联络人是施红。", ("person", "施红"))
        await self.record(
            "office", "施红的办公室在翠柳楼。", ("person", "施红"), ("place", "翠柳楼")
        )
        card = (await self.view()).sessions[0].cards[0].memory
        q = "水月项目的联络人在哪栋楼办公？"
        self.assertIn("翠柳楼", await self.ask(q, recall_limit=1))
        with api.open_state(self.home) as db:
            api.disconnect(
                api.AtomicStore(db, self.root, "cut", now=self.clock),
                card.id,
                card.version,
                "project",
                "水月",
            )
        self.assertNotIn("翠柳楼", await self.ask(q, recall_limit=1))

    async def test_previous_release_can_read_an_unindexed_move_without_relinking_names(
        self,
    ):
        contact = ("person", "李涛")
        await self.record(
            "roles", "远渡项目的主管是李涛。", contact, ("project", "远渡")
        )
        await self.record(
            "initial",
            ["李涛的办公室在白杨楼。", "新楼还在装修。"],
            contact,
            ("place", "白杨楼"),
        )
        await self.record(
            "later", "李涛的办公室已搬到松柏楼。", contact, ("place", "松柏楼")
        )
        with api.open_state(self.home) as db, db:
            db.execute("""UPDATE memory_spans SET parts=NULL WHERE turn_id IN
              (SELECT turn_id FROM turns WHERE session_id='later')""")
        now = await self.ask("远渡项目的主管在哪里办公？", recall_limit=1)
        self.assertIn("松柏楼", now)
        self.assertNotIn("白杨楼", now)
        prior = await self.ask("李涛的办公室搬迁前在哪里？")
        self.assertIn("白杨楼", prior)
        self.assertNotIn("松柏楼", prior)
        card = (await self.view()).sessions[-1].cards[0].memory
        with api.open_state(self.home) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT parts FROM memory_spans WHERE version_id=?", (card.rowid,)
                ).fetchone()[0]
            )
            api.disconnect(
                api.AtomicStore(db, self.root, "cut", now=self.clock),
                card.id,
                card.version,
                "place",
                "松柏楼",
            )
        [span] = (await self.view()).sessions[-1].cards[0].evidence
        self.assertIsNone(span.relation)
        self.assertNotIn(("place", "松柏楼"), span.entities)

    async def test_separate_relations_in_one_message_keep_their_offsets_and_permissions(
        self,
    ):
        source = "虹桥项目的经理是徐衡。  虹桥项目的会计是李盈。"
        manager, accountant = ("person", "徐衡"), ("person", "李盈")
        await self.record("roles", source, manager, accountant)
        [card] = (await self.view()).sessions[0].cards
        [span] = card.evidence
        self.assertIsNone(span.relation)
        self.assertEqual(span.quote, source)
        self.assertEqual(
            [s.relation for s in span.statements()],
            [("虹桥项目", "经理", "徐衡"), ("虹桥项目", "会计", "李盈")],
        )
        with api.open_state(self.home) as db:
            raw = db.execute("SELECT parts FROM memory_spans").fetchone()[0]
            self.assertNotIn("虹桥", raw)
            offsets = json.loads(raw)["statements"]
            self.assertEqual(
                [tuple(source[a:b] for a, b in piece["relation"]) for piece in offsets],
                [s.relation for s in span.statements()],
            )
            api.disconnect(
                api.AtomicStore(db, self.root, "cut", now=self.clock),
                card.memory.id,
                card.memory.version,
                *manager,
            )
        state = await self.view()
        [span] = state.sessions[0].cards[0].evidence
        first, second = span.statements()
        self.assertIsNone(first.relation)
        self.assertEqual(second.relation, ("虹桥项目", "会计", "李盈"))
        self.assertIn("虹桥项目 → 会计 → 李盈", state.describe("episodes"))
        self.assertNotIn("经理 → 徐衡", state.describe("episodes"))

    async def test_independent_changes_inside_one_turn_are_retrievable_per_subject(
        self,
    ):
        first, second = ("person", "徐衡"), ("person", "李盈")
        await self.record(
            "before",
            "徐衡的办公室在绿湖楼。李盈的办公室在红桥楼。",
            first,
            second,
            ("place", "绿湖楼"),
            ("place", "红桥楼"),
        )
        await self.record(
            "after",
            "李盈的办公室已迁至新桥楼。徐衡的办公室已搬到了梅林园。",
            first,
            second,
            ("place", "新桥楼"),
            ("place", "梅林园"),
        )
        for query, answer in (
            ("李盈搬迁前的办公室在哪里？", "红桥楼"),
            ("徐衡现在在哪里办公？", "梅林园"),
        ):
            sent = await self.ask(query, recall_limit=1)
            self.assertIn(answer, sent)
            for other in {"绿湖楼", "红桥楼", "新桥楼", "梅林园"} - {answer}:
                self.assertNotIn(other, sent)

    async def test_separate_clauses_never_fill_in_each_others_endpoints(self):
        await self.record(
            "maybe",
            "宋飞的办公室可能在风月楼。王白的办公室在章台楼。",
            ("person", "宋飞"),
            ("person", "王白"),
            ("place", "章台楼"),
            ("place", "风月楼"),
        )
        [span] = (await self.view()).sessions[0].cards[0].evidence
        first, second = span.statements()
        self.assertIsNone(first.relation)
        self.assertEqual(second.relation, ("王白", "办公室", "章台楼"))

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
        policy = api.MemoryPolicy(
            strategy="cards", retrieval=api.RetrievalConfig(recall_limit=1)
        )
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

    async def test_one_project_can_have_different_venue_questions(self):
        project = ("project", "苍山")
        await self.record(
            "hike", "苍山项目的徒步活动在南岭。", project, ("place", "南岭")
        )
        await self.record("talk", "苍山项目的讲座在西馆。", project, ("place", "西馆"))
        sent = await self.ask("苍山项目的讲座在哪儿举行？")
        self.assertIn("西馆", sent)
        self.assertNotIn("南岭", sent)

    async def test_a_project_and_a_person_select_the_right_utterances_in_a_mixed_card(
        self,
    ):
        texts = [
            "两位同事都叫江遥。",
            "设计师江遥参与松石项目。",
            "销售部也有位江遥，住在金澜市。",
            "我不知道设计师江遥住哪里。",
        ]
        await self.record(
            "mixed", texts, ("person", "江遥"), ("project", "松石"), ("place", "金澜市")
        )
        sent = await self.ask("松石项目的设计师江遥住在哪座城市？")
        self.assertIn("设计师江遥参与松石项目", sent)
        self.assertIn("不知道设计师江遥住哪里", sent)
        self.assertNotIn("金澜市", sent)
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual([s.quote for s in card.evidence], texts)
        self.assertIn("金澜市", await self.ask("帮我回顾两位江遥的情况"))

    async def test_two_named_anchors_survive_a_tight_context_and_strong_word_matches(
        self,
    ):
        project = ("project", "烛火")
        person = ("person", "方渔")
        await self.record(
            "confirmed",
            "烛火项目由方渔负责，他的证件留在雪川馆。",
            project,
            person,
            ("place", "雪川馆"),
        )
        self.now += 185 * 86400
        await self.record("other", "烛火项目负责人的证件存放位置不在表里。", project)
        await self.record("team", "上周有人问过方渔负责人的证件存放位置。", person)
        question = "烛火项目负责人方渔的证件存放位置在哪儿？"
        self.assertIn("雪川馆", await self.ask(question, recall_limit=1))

    async def test_qualified_statement_does_not_leak_the_address_in_a_single_turn(self):
        text = "我的两个朋友同名。赵辰负责冬石项目的宣传。萨克斯手也叫赵辰，他家在雨岛。我不知道负责宣传的赵辰住哪儿。"
        await self.record(
            "one", text, ("person", "赵辰"), ("project", "冬石"), ("place", "雨岛")
        )
        sent = await self.ask("负责冬石项目宣传的赵辰住在哪儿？")
        self.assertIn("赵辰负责冬石项目的宣传", sent)
        self.assertIn("不知道负责宣传的赵辰住哪儿", sent)
        self.assertNotIn("雨岛", sent)
        self.assertIn(text, await self.ask("我认识哪些叫赵辰的人？"))

    async def test_only_verified_mentions_can_supply_a_cross_session_route(self):
        await self.record("recent", "海棠项目已经开始了。", ("project", "海棠"))
        await self.record("other", "我去图书馆还书。", ("place", "图书馆"))
        with api.open_state(self.home) as db, db:
            # An old card-level tag without a citeable span must never link the sessions.
            db.execute(
                "INSERT INTO memory_entities VALUES((SELECT max(version_id) FROM memory_cards),'project','海棠')"
            )
        self.assertFalse((await self.view()).connections)
        self.assertNotIn(
            "图书馆", await self.ask("海棠项目有哪些进展？", recall_limit=1)
        )

    async def test_a_single_card_can_report_the_same_attribute_for_different_works(
        self,
    ):
        source = ["我收到了名单。", "《云梯》的作者是许河。", "《雪国》的作者是苏暮。"]
        await self.record(
            "books",
            source,
            ("work", "云梯"),
            ("work", "雪国"),
            ("person", "许河"),
            ("person", "苏暮"),
        )
        sent = await self.ask("《云梯》的作者是谁？")
        self.assertIn("许河", sent)
        self.assertNotIn("苏暮", sent)
        both = await self.ask("《云梯》和《雪国》的作者分别是谁？")
        self.assertIn("许河", both)
        self.assertIn("苏暮", both)

    async def test_a_specific_joint_subject_leaves_word_matches_out_of_the_request(
        self,
    ):
        await self.record(
            "team",
            "我认识两位同名的葛琳。独角兽项目的制片人是葛琳。另一位葛琳家在北湖。我不知道制片人葛琳的住址。",
            ("project", "独角兽"),
            ("person", "葛琳"),
            ("place", "北湖"),
        )
        await self.record("guest", "制片人邀请编剧参加晚会。")
        await self.record("address", "请柬上没有住址。")
        sent = await self.ask("独角兽项目制片人葛琳住址在哪座城市？")
        self.assertIn("制片人葛琳的住址", sent)
        for bad in ("北湖", "晚会", "请柬"):
            self.assertNotIn(bad, sent)

    async def test_another_projects_demo_cannot_cancel_a_grouped_plan(self):
        east, west = ("project", "东山"), ("project", "西山")
        await self.record(
            "plans",
            ["东山项目周一培训。", "西山项目周四演示。"],
            east,
            west,
            kind="plan",
        )
        await self.record(
            "news", "东山项目周四演示已取消。", east, kind="event", subject="演示"
        )
        view = await self.view()
        self.assertIn("西山项目周四演示", view.describe("episodes"))
        self.assertIn("东山项目周一培训", view.describe("episodes"))
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_changes").fetchone(), (0,)
            )
        self.assertIn("西山项目周四演示", await self.ask("西山项目的演示安排是什么？"))

    async def test_a_speaker_does_not_have_to_repeat_their_name_in_each_sentence(self):
        person = ("person", "Robin")
        await self.record(
            "answer",
            "Robin: The dates are set. Our kayaking trip starts August 7.",
            person,
        )
        await self.record(
            "noise", "Robin: My kayak broke during the last kayaking trip.", person
        )
        sent = await self.ask("When is Robin going on a kayaking trip?")
        self.assertIn("August 7", sent)
        self.assertIn("Robin: The dates are set.", sent)

    async def test_a_comparison_does_not_prioritize_the_two_speakers_greeting_each_other(
        self,
    ):
        lily, rob = ("person", "Lily"), ("person", "Robin")
        await self.record(
            "music", "Lily: Music lessons are my favorite outdoor activity.", lily
        )
        await self.record(
            "kayak", "Robin: Kayaking is my favorite outdoor activity.", rob
        )
        await self.record("thanks", "Robin: Thanks, Lily!", lily, rob)
        sent = await self.ask(
            "Compare Lily and Robin's favorite outdoor activity.", recall_limit=2
        )
        self.assertIn("Kayaking", sent)
        self.assertIn("Music lessons", sent)
        self.assertNotIn("Thanks, Lily", sent)

    async def test_same_spelling_can_describe_a_project_and_a_book_in_a_single_card(
        self,
    ):
        texts = [
            "云岛项目交付地点是兰湾。",
            "《云岛》的作者是孙迪。",
            "云岛这个名字不错。",
        ]
        await self.record(
            "named",
            texts,
            ("project", "云岛项目"),
            ("work", "《云岛》"),
            ("place", "兰湾"),
            ("person", "孙迪"),
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(
            [{t for t in s.entities if t[1] == "云岛"} for s in card.evidence],
            [{("project", "云岛")}, {("work", "云岛")}, set()],
        )
        for q, want, avoid in [
            ("云岛项目交付地点在哪里？", "兰湾", "孙迪"),
            ("《云岛》的作者是谁？", "孙迪", "兰湾"),
        ]:
            sent = await self.ask(q)
            self.assertIn(want, sent)
            self.assertNotIn(avoid, sent)
        broad = await self.ask("我在哪里用过云岛这个名字？")
        self.assertIn("孙迪", broad)
        self.assertIn("兰湾", broad)

    async def test_roles_in_separate_sessions_disambiguate_a_busy_project(self):
        project = ("project", "星泉")
        for sid, name, role, office in [
            ("a", "柯胜", "策展人", "葵花楼"),
            ("b", "程林", "制片人", "西塘楼"),
            ("c", "周舟", "摄影师", "小岛楼"),
        ]:
            person = ("person", name)
            await self.record(sid, f"星泉项目的{role}是{name}。", project, person)
            await self.record(
                sid + "2", f"{name}在{office}办公。", person, ("place", office)
            )
        sent = await self.ask("星泉项目的策展人在哪里办公？")
        self.assertIn("葵花楼", sent)
        self.assertNotIn("西塘楼", sent)
        self.assertNotIn("小岛楼", sent)
        self.assertIn("策展人是柯胜", sent)

    async def test_a_changed_source_session_severs_its_quoted_relationship(self):
        await self.record("session-a", "南城展览由夏池安排。", ("person", "夏池"))
        with api.open_state(self.home) as db, db:
            db.execute(
                "UPDATE turns SET session_id='unrelated' WHERE session_id='session-a'"
            )
        [card] = (await self.view()).sessions[0].cards
        self.assertFalse(card.evidence)
        self.assertFalse(card.entities)

    async def test_an_unlabelled_value_needs_a_unique_independent_named_source(self):
        project = ("project", "春涧")
        await self.record("origin", "春涧项目的联系人是孟羽。", project)
        question = "春涧项目的联系人在哪里办公？"
        [origin] = (await self.view()).sessions[0].cards
        self.assertEqual(origin.entities, (project,))
        [source] = origin.evidence
        self.assertEqual(source.relation, ("春涧项目", "联系人", "孟羽"))
        with api.open_state(self.home) as db:
            parts = json.loads(
                db.execute("SELECT parts FROM memory_spans").fetchone()[0]
            )
            self.assertEqual(
                tuple(source.quote[i:j] for i, j in parts["relation"]), source.relation
            )
        await self.record(
            "office", "孟羽的办公室在五号院。", ("person", "孟羽"), ("place", "五号院")
        )
        self.assertIn("五号院", await self.ask(question, recall_limit=1))
        self.assertNotIn(
            "五号院", await self.ask("春涧项目的设计师在哪里办公？", recall_limit=1)
        )
        self.assertNotIn(
            "五号院", await self.ask(question, graph=False, recall_limit=1)
        )
        await self.record("shop", "《孟羽》有一场签售会。", ("work", "孟羽"))
        self.assertNotIn("五号院", await self.ask(question, recall_limit=1))

    async def test_a_manually_detached_value_does_not_turn_into_an_unlabelled_bridge(
        self,
    ):
        project, person = ("project", "明峰"), ("person", "文旭")
        await self.record("origin", "明峰项目的联络人是文旭。", project, person)
        await self.record("office", "文旭在栖岩楼办公。", person, ("place", "栖岩楼"))
        q = "明峰项目的联络人在哪里办公？"
        self.assertIn("栖岩楼", await self.ask(q, recall_limit=1))
        card = (await self.view()).sessions[0].cards[0]
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.root, "edit", now=self.clock)
            api.disconnect(store, card.memory.id, 1, *person)
        self.assertNotIn("栖岩楼", await self.ask(q, recall_limit=1))
        self.assertIsNone((await self.view()).sessions[0].cards[0].evidence[0].relation)

    async def test_an_english_role_can_match_an_inflected_action(self):
        person = ("person", "Avery")
        await self.record(
            "lead", "Avery is the manager of Project Lynx.", person, ("project", "Lynx")
        )
        await self.record(
            "office", "Avery works in Danton.", person, ("place", "Danton")
        )
        await self.record(
            "trip", "Avery recently visited North Bay.", person, ("place", "North Bay")
        )
        for q in (
            "Where does the manager of Project Lynx work?",
            "Where does Avery work?",
        ):
            sent = await self.ask(q)
            self.assertIn("Danton", sent)
            self.assertNotIn("North Bay", sent)

    async def test_a_travel_destination_alone_does_not_establish_a_work_location(self):
        person = ("person", "许唯")
        await self.record(
            "lead", "微澜项目的负责人是许唯。", ("project", "微澜"), person
        )
        await self.record("trip", "许唯去榕州看了画展。", person, ("place", "榕州"))
        sent = await self.ask("微澜项目的负责人在哪里工作？")
        self.assertIn("许唯", sent)
        self.assertNotIn("榕州", sent)

    async def test_disagreement_only_hides_the_uncertain_end_of_a_chain(self):
        person = ("person", "白江")
        await self.record(
            "lead", "苍山项目的制片人是白江。", ("project", "苍山"), person
        )
        for sid, name in [("a", "红树湾"), ("b", "盐溪")]:
            await self.record(sid, f"白江的工作室在{name}。", person, ("place", name))
        sent = await self.ask("苍山项目制片人的工作室在哪里？")
        self.assertIn("制片人是白江", sent)
        self.assertIn("无法唯一核实", sent)
        self.assertNotIn("红树湾", sent)
        self.assertNotIn("盐溪", sent)

    async def test_negative_conditional_and_qualified_values_do_not_get_a_relation(
        self,
    ):
        for i, text in enumerate(
            (
                "星门项目的联系人不是张岚。",
                "星门项目的联系人可能是张岚。",
                "星门项目的联系人是张岚吗？",
                "星门项目的联系人是张岚，不过还没定。",
                "星门项目的联系人曾经是张岚。",
                "星门项目的联系人是张岚。已换人。",
                "星门项目的联系人是待定。",
            )
        ):
            await self.record(f"c{i}", text, ("project", "星门"))
        view = await self.view()
        self.assertEqual(len(view.sessions), 7)
        for session in view.sessions:
            self.assertIsNone(session.cards[0].evidence[0].relation)

    async def test_incomplete_answer_keeps_only_the_known_part_of_a_named_action(self):
        await self.record(
            "request",
            "文川项目由许唯负责筹备招待会。",
            ("project", "文川"),
            ("person", "许唯"),
        )
        await self.record(
            "walk", "许唯去凤凰城旅游。", ("person", "许唯"), ("place", "凤凰城")
        )
        await self.record(
            "other",
            "文川项目由年君负责整理文档。",
            ("project", "文川"),
            ("person", "年君"),
        )
        sent = await self.ask("文川项目负责筹备招待会的人在哪里工作？")
        self.assertIn("许唯负责筹备招待会", sent)
        self.assertNotIn("凤凰城", sent)
        self.assertNotIn("年君", sent)

    async def test_named_subject_seeds_the_path_before_an_unrelated_field_match(self):
        for person in ("徐可", "张丹", "高理"):
            await self.record(
                person,
                f"{person}参与了远星项目。",
                ("project", "远星"),
                ("person", person),
            )
        await self.record(
            "design",
            "远星项目的设计师是黎千。",
            ("project", "远星"),
            ("person", "黎千"),
        )
        await self.record(
            "office", "黎千在宁苑楼工作。", ("person", "黎千"), ("place", "宁苑楼")
        )
        for office, company in (("宁苑楼", "南园公司"), ("紫夜城", "知微公司")):
            await self.record(
                office,
                f"{office}的大楼由{company}管理。",
                ("place", office),
                ("organization", company),
            )
        sent = await self.ask(
            "远星项目设计师工作的大楼由哪家公司管理？", recall_limit=1
        )
        self.assertIn("设计师是黎千", sent)
        self.assertIn("宁苑楼工作", sent)
        self.assertIn("南园公司", sent)
        self.assertNotIn("知微公司", sent)

    async def test_a_stale_quote_cannot_survive_by_falling_back_to_full_card_content(
        self,
    ):
        first = "零杉项目的备份保存在霜林机房。"
        second = "我保留了校验副本。"
        await self.record("backup", [first, second], ("project", "零杉"))
        question = "零杉项目的备份保存在哪里？"
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "check", self.policy, now=self.clock
            )
            engine.prepare(question)
            self.assertIn(first, str(engine.references()))
            with db:
                db.execute(
                    """UPDATE turns SET messages=json_set(messages, '$[0].content','这是另一个任务。')
                              WHERE session_id='backup' AND json_extract(messages,'$[0].content')=?""",
                    (second,),
                )
            self.assertNotIn(second, str(engine.references()))
            self.assertIn(
                second, db.execute("SELECT content FROM memory_versions").fetchone()[0]
            )
        self.assertNotIn(second, await self.ask(question))
        inspected = await self.view()
        [card] = inspected.sessions[0].cards
        self.assertTrue(card.source_invalid)
        self.assertNotIn(("project", "零杉"), card.entities)
        self.assertIn("来源已失效", inspected.describe("episodes", show_ids=False))

    async def test_a_profile_loses_support_when_one_of_its_sources_changes(self):
        for sid, text in (
            ("a", "我偏好深色主题，写代码更舒服。"),
            ("b", "我一直喜欢深色主题，配置开发环境时用它。"),
        ):
            await self.record(sid, text, kind="preference", signal="主题=深色")
        [profile] = (await self.view()).profiles
        self.assertTrue(profile.active)
        with api.open_state(self.home) as db, db:
            db.execute("UPDATE turns SET session_id='unrelated' WHERE session_id='a'")
        self.assertFalse(any(p.active for p in (await self.view()).profiles))
        self.assertNotIn("开发主题=深色", await self.ask("推荐我用什么开发主题？"))

    async def test_deleted_evidence_never_returns_from_agent_search_or_resume(self):
        text = "烁阳项目的迎新会在玉子楼举行。"
        await self.record("launch", text, ("project", "烁阳"))
        await self.record("more", "烁阳项目招收志愿者。", ("project", "烁阳"))
        [first] = (await self.view()).sessions[0].cards
        with api.open_state(self.home) as db, db:
            db.execute("DELETE FROM turns WHERE session_id='launch'")
        queries = ["迎新会", first.memory.id, "entity:烁阳"]
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=tuple(
                    api.ToolCall(f"t{i}", "memory_search", json.dumps({"query": q}))
                    for i, q in enumerate(queries)
                )
            ),
            api.AssistantMessage("完成"),
        ]
        await self.ask("检查之前的活动")
        results = [
            m.content
            for m in self.model.complete.await_args.args[0]
            if isinstance(m, api.ToolResult)
        ]
        self.assertEqual(len(results), len(queries))
        for q, reply in zip(queries, results, strict=True):
            with self.subTest(query=q):
                self.assertNotIn("玉子楼", reply)
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "resume", self.policy, now=self.clock
            )
            with self.assertRaisesRegex(ValueError, "记忆已变化"):
                engine.restore_sources([(first.memory.id, 1, 1, "active", True)])

    async def test_content_changed_outside_a_card_is_never_an_antecedent(self):
        await self.record("expo", "银帆项目的展览在绿谷举行。", ("project", "银帆"))
        with api.open_state(self.home) as db, db:
            db.execute("""UPDATE turns SET messages=json_set(messages, '$[0].content','完全无关的未经整理的新内容。')
                          WHERE session_id='expo'""")
        self.now += 60
        await self.say("银帆项目的展览开始售票了。", "expo", self.policy)
        self.model.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        await api.consolidate_memory(
            self.model, **self.scope, policy=self.policy, now=self.clock
        )
        materials = self.model.complete.await_args.args[0][-1].content
        self.assertIn("开始售票", materials)
        self.assertNotIn("完全无关", materials)

    async def test_qualified_place_has_a_verbatim_owner_field_and_value(self):
        for sid, text, who, where, expected in (
            (
                "office",
                "阮云的办公室在金原楼。",
                "阮云",
                "金原楼",
                ("阮云", "办公室", "金原楼"),
            ),
            (
                "other",
                "Noah's studio is in Clover Park.",
                "Noah",
                "Clover Park",
                ("Noah", "studio", "Clover Park"),
            ),
            ("negative", "张启的办公室不在朝阳巷。", "张启", "朝阳巷", None),
            ("prior", "杨霞的工作室原来在临溪楼。", "杨霞", "临溪楼", None),
            ("temporary", "李楠的教室暂在北街。", "李楠", "北街", None),
            (
                "venue",
                "文惜的会场设在西风馆。",
                "文惜",
                "西风馆",
                ("文惜", "会场", "西风馆"),
            ),
            ("old", "杨羽的工作室以前在烟雨楼。", "杨羽", "烟雨楼", None),
            ("hearsay", "谷青的工作室可能在南林阁。", "谷青", "南林阁", None),
            ("visit", "温文去长安桥看画展。", "温文", "长安桥", None),
        ):
            await self.record(sid, text, ("person", who), ("place", where))
            with self.subTest(sid=sid):
                card = (await self.view()).sessions[-1].cards[0]
                self.assertEqual(card.evidence[0].relation, expected)
        await self.record("no_tag", "连清的办公室在凌霄楼。", ("person", "连清"))
        self.assertIsNone(
            (await self.view()).sessions[-1].cards[0].evidence[0].relation
        )
        with api.open_state(self.home) as db:
            parts = json.loads(
                db.execute(
                    "SELECT parts FROM memory_spans WHERE version_id=1"
                ).fetchone()[0]
            )
            self.assertNotIn("金原楼", str(parts))
            self.assertEqual(parts["relation"], [[0, 2], [3, 6], [7, 10]])
            self.assertTrue(parts["named"])

    async def test_a_past_or_negated_address_cannot_complete_a_present_location(self):
        for i, qualifier in enumerate(("原来", "不", "暂时")):
            project = f"珊瑚{i}"
            name = f"童欣{i}"
            await self.record(
                f"root{i}",
                f"{project}项目的翻译是{name}。",
                ("project", project),
                ("person", name),
            )
            await self.record(
                f"place{i}",
                f"{name}的办公室{qualifier}在溪湖馆。",
                ("person", name),
                ("place", "溪湖馆"),
            )
            with self.subTest(qualifier=qualifier):
                sent = await self.ask(
                    f"{project}项目的翻译现在在哪里办公？", recall_limit=1
                )
                self.assertIn(name, sent)
                self.assertNotIn("溪湖馆", sent)
