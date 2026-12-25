"""Source competition, through the same API used for a live turn."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.policy = api.MemoryPolicy()

    def turn(self, key):
        return api.AtomicStore(self.db, self.root, key)

    def read(self, question):
        engine = api.MemoryEngine(self.db, self.home, self.root, "read", self.policy)
        engine.prepare(question)
        return engine.context_references()

    def test_project_inventory_is_not_replaced_by_confirmed_personal_choices(self):
        for project, tool in zip(("北极", "星河", "青梅"), ("Ava", "Ava", "Dart")):
            self.turn(project).record(
                f"{project}的测试框架是 {tool}。", aliases=[project], domain="软件测试"
            )
        for attr, tool in (
            ("数据库", "DuckDB"),
            ("编辑器", "Vim"),
            ("架构", "MVC"),
            ("格式", "Arrow"),
        ):
            for name in ("云海", "蓝鲸"):
                self.turn(name + attr).record(
                    f"我在{name}选择 {tool} 作为{attr}。",
                    kind="decision",
                    aliases=[name, attr],
                )
        store = self.turn("review")
        self.assertEqual(len(api.profiles(store)), 4)
        for p in api.profiles(store):
            api.review_profile(store, self.policy, p.id, approve=True)
        refs = self.read("软件测试方面，哪些项目的测试框架相同，哪个例外？")
        body = "\n".join(r.content for r in refs)
        for text in ("北极", "星河", "青梅", "Ava", "Dart"):
            self.assertIn(text, body)
        self.assertNotIn("L3", {r.level for r in refs})
        self.assertIn(
            "编辑器=Vim",
            " ".join(r.content for r in self.read("我偏好的编辑器是什么？")),
        )

    def test_broad_domain_leaves_space_for_direct_hits_outside_it(self):
        for i in range(8):
            self.turn(str(i)).record(f"Studio discussion {i}", domain="studio")
        item = self.turn("units").record("Our flooring uses cork panels.")
        team = self.turn("building").record(
            "The studio flooring team met in the studio."
        )
        self.turn("owner").record("The studio flooring project started last spring.")
        refs = self.read("What studio flooring did we use?")
        self.assertTrue(any(r.level == "L2" for r in refs))
        self.assertIn(item.id, {m for r in refs for m, _ in r.sources})
        self.assertIn(team.id, {m for r in refs for m, _ in r.sources})
        self.assertLessEqual(sum(len(r.sources) for r in refs), 8)

    def test_group_does_not_split_a_measurement_in_the_actual_prompt(self):
        text = (
            "We finished reorganizing the books on the shelves in our libraries this "
            "week and my collection includes 76 signed editions of novels."
        )
        self.turn("recent").record(text, aliases=["libraries"])
        self.turn("other").record(
            "Our libraries have three reading rooms.", aliases=["libraries"]
        )
        refs = self.read("libraries")
        self.assertIn("76 signed editions", " ".join(r.content for r in refs))

    def test_old_explicit_favorite_survives_recent_general_mentions(self):
        original = self.turn("first").record(
            "I love all teas, but jasmine is my top pick.",
            kind="preference",
            aliases=["tea"],
            domain="tea",
        )
        for n in range(16):
            self.turn(str(n)).record(
                f"My notes for tea event {n} on the favorite type of tea poll.",
                aliases=["tea"],
                domain="tea",
            )
        refs = self.read("My favorite tea?")
        self.assertIn(original.id, {m for r in refs for m, _ in r.sources})

    def test_tagged_role_and_value_can_change_order_without_losing_ownership(self):
        for name, text in (
            (
                "North",
                "At North, after a trial I personally settled on Pixi for the package manager.",
            ),
            ("South", "On South, for the package manager I opted for Pixi."),
            ("West", "At West my coworker picked Pixi for the package manager."),
            ("East", "At East I temporarily opted for Pixi for the package manager."),
        ):
            self.turn(name).record(
                text, kind="decision", aliases=[name, "package manager", "Pixi"]
            )
        [pending] = api.profiles(self.turn("read"))
        self.assertEqual(pending.signal, "package manager=Pixi")
        self.assertEqual(
            {m.content.split()[1].strip(",") for m in pending.sources},
            {"North", "South"},
        )

    def test_specific_test_domain_beats_a_generic_english_label(self):
        for i in range(3):
            self.turn(f"tools{i}").record(
                f"I used software package {i}", domain="software"
            )
            self.turn(f"tests{i}").record(
                f"Project {i} uses runner {i}.", domain="软件测试"
            )
        refs = self.read(
            "Which projects share a testing framework in software testing?"
        )
        [group] = [r for r in refs if r.level == "L2"]
        self.assertIn("软件测试", group.content)

    def test_named_project_beats_unrelated_matches_on_requested_fields(self):
        self.policy = api.MemoryPolicy(
            topics=False, retrieval=api.RetrievalConfig(max_sources=2)
        )
        owner = self.turn("lead").record("流沙由贺工牵头。", aliases=["流沙", "牵头"])
        self.turn("flow").record("流沙的构建工具是 Ninja。", aliases=["流沙"])
        for n in range(5):
            self.turn(f"note{n}").record(f"下周的流沙例会准备第{n}次演示。")
        for n in range(6):
            self.turn(f"other{n}").record(
                f"代号{n}项目的负责人维护构建工具。", aliases=[f"代号{n}"]
            )
        refs = self.read("整理流沙项目的负责人和构建工具。")
        self.assertIn(owner.id, {m for r in refs for m, _ in r.sources})

    def test_why_question_keeps_the_reviewed_pair_without_unrelated_direct_hits(self):
        self.policy = api.MemoryPolicy(graph="auto")
        for i, (reason, action, question) in enumerate(
            (
                (
                    "老站的水位计报废了。",
                    "为此我启用了备用传感器。",
                    "启用备用传感器的原因是什么？",
                ),
                (
                    "西码头的护栏坍塌了。",
                    "我把早班轮渡迁到了东码头。",
                    "早班轮渡迁往东码头的原因是什么？",
                ),
            )
        ):
            with self.subTest(prompt=question):
                reason_record = self.turn(f"cause{i}").record(reason, kind="event")
                decision = self.turn(f"action{i}").record(
                    action,
                    kind="decision",
                    related_id=reason_record.id,
                    relation="caused_by",
                )
                self.turn(f"noise{i}").record("旧传感器的原因报告已存放在东码头。")
                refs = self.read(question)
                self.assertEqual(
                    {r for ref in refs for r in ref.sources},
                    {(reason_record.id, 1), (decision.id, 1)},
                )
        for question in (
            "海上救援站的原因是什么？",
            "夜班轮渡迁往东码头的原因是什么？",
            "改用红外传感器的原因是什么？",
            "早班轮渡迁往东码头的原话是什么？",
            "启用备用传感器的时间是什么？",
        ):
            with self.subTest(prompt=question):
                self.assertFalse(self.read(question))

    def test_personal_destinations_exclude_plans_and_unrelated_words(self):
        for name, quote in (
            ("Lisbon", "I've been to Lisbon yesterday!"),
            ("Bath", "Took a trip to Bath to meet my brother."),
        ):
            self.turn(name).record(quote, kind="event", aliases=[name])
        for i in range(24):
            self.turn(f"note{i}").record(
                f"Cities I plan to travel to in year {i}.",
                kind="plan",
                aliases=["travel"],
            )
        self.turn("friend").record("My sister visited Madrid.", kind="event")
        self.turn("negated").record("I never visited Lima.", kind="event")
        self.turn("news").record("I visited the travel website.", kind="experience")
        refs = self.read("Which cities did I travel to?")
        text = " ".join(r.content for r in refs)
        self.assertIn("Lisbon", text)
        self.assertIn("Bath", text)
        self.assertEqual(sum(len(r.sources) for r in refs), 2)

    def test_current_reading_question_excludes_recommendations_and_other_people(self):
        reading = self.turn("book").record(
            'I am reading "The Glass Bead Game".', kind="experience"
        )
        self.turn("suggestion").record("I might read Solaris.", kind="plan")
        self.turn("other").record('My friend was reading "Emma".', kind="experience")
        for i in range(8):
            self.turn(str(i)).record(
                f"Book number {i} on the business reading list.", domain="business"
            )
        refs = self.read("What business book was I reading?")
        self.assertEqual([r.sources for r in refs], [((reading.id, 1),)])

    def test_only_english_function_words_do_not_warrant_a_memory(self):
        note = self.turn("bank").record("I had to close my account in the spring.")
        self.turn("music").record("I was going to the festival with my friends.")
        self.assertFalse(self.read("What was the name of my optician?"))
        self.assertIn(
            note.id,
            {
                key
                for ref in self.read("When did I close my account?")
                for key, _ in ref.sources
            },
        )
        self.assertTrue(api.recall(self.turn("manual"), "my").hits)

    def test_why_recovers_personal_reason_before_trimming_candidates(self):
        self.policy = api.MemoryPolicy(
            retrieval=api.RetrievalConfig(candidate_limit=5, max_sources=2)
        )
        why = self.turn("origin").record(
            "I joined the ceramics club because I wanted to learn glazing.",
            aliases=["ceramics club"],
            kind="decision",
        )
        for i in range(24):
            self.turn(f"announcements{i}").record(
                f"My ceramics club announcement {i} about who will join the club.",
                aliases=["ceramics club"],
            )
        self.turn("other").record("I joined the running club because I love racing.")
        self.turn("someone").record("My friend joined the ceramics club because of me.")
        self.turn("unrelated").record("I left the ceramics club because I moved.")
        refs = self.read("Why did I decide to join the ceramics club?")
        self.assertEqual([r.sources for r in refs], [((why.id, 1),)])

    def test_chinese_reason_preserves_actor_and_subject(self):
        why = self.turn("start").record(
            "我加入了木工社，因为想学榫卯。", kind="decision"
        )
        self.turn("friend").record("同事加入木工社，因为他喜欢家具。")
        self.turn("what").record("木工社在城北，每周有一次讲座。")
        self.turn("other").record("我加入读书会的原因是结交新朋友。")
        self.assertEqual(
            [r.sources for r in self.read("我当初为什么加入木工社？")],
            [((why.id, 1),)],
        )
        self.assertFalse(self.read("我当初为什么加入摄影社？"))

    def test_ideal_space_recovers_multiple_attributes_across_approved_atoms(self):
        attrs = [
            self.turn(str(n)).record(text, kind=kind, aliases=["pottery studio", label])
            for n, (text, kind, label) in enumerate(
                [
                    ("My ideal pottery studio overlooks the bay.", "preference", "bay"),
                    ("I found a spot with wide windows.", "event", "windows"),
                    ("I want stone worktops.", "preference", "worktops"),
                ]
            )
        ]
        for i in range(25):
            self.turn(f"noise{i}").record(
                f"Pottery studio class {i} opens this evening.",
                aliases=["pottery studio"],
            )
        self.turn("alt").record("My ideal office has bright lights.", kind="preference")
        refs = self.read("What did I want my ideal pottery studio to look like?")
        self.assertEqual({m.id for m in attrs}, {s for r in refs for s, _ in r.sources})

    def test_automatic_api_uses_the_same_scope_but_explicit_search_stays_literal(self):
        store = self.turn("ordinary")
        event = store.record("我去年去了苏州。", kind="event")
        other = self.turn("later").record("哪些城市适合秋游？", kind="plan")
        foreign = api.AtomicStore(self.db, self.root / "elsewhere", "foreign")
        foreign.record("我去年去了南宁。", kind="event")
        logs = []
        query = "我去过哪些城市？"
        found = api.recall(
            store, query, automatic=True, graph="auto", on_trace=logs.append
        )
        self.assertEqual([h.memory for h in found.hits], [event])
        self.assertEqual(logs[-1].data["personal_intent"], "destinations")
        self.assertNotIn("苏州", str(logs[-1].data))
        self.assertIn(other, [h.memory for h in api.recall(store, query).hits])

    def test_why_can_also_follow_an_explicit_cause_at_current_version(self):
        self.policy = api.MemoryPolicy(graph="auto")
        why = self.turn("why").record("My bus route was cancelled.")
        what = self.turn("what").record(
            "I joined the cycling club.",
            kind="decision",
            related_id=why.id,
            relation="caused_by",
            aliases=["cycling club"],
        )
        self.turn("distraction").record(
            "My sister picked up her new cycling club jersey.", aliases=["cycling club"]
        )
        refs = self.read("Why did I join the cycling club?")
        self.assertEqual({s for r in refs for s, _ in r.sources}, {what.id, why.id})
        self.turn("forget").forget(why.id, why.version)
        refs = self.read("Why did I join the cycling club?")
        self.assertNotIn("cancelled", " ".join(r.content for r in refs))

    def test_personal_lookup_handles_more_than_the_supplement_templates(self):
        trips = [
            self.turn(f"t{n}").record(text, kind="experience")
            for n, text in enumerate(
                [
                    "I went to Kyoto last week.",
                    "Last summer I visited Bergen with my sister.",
                ]
            )
        ]
        self.turn("office").record("I am reading a work email.", kind="experience")
        self.turn("dream").record("I wanted to visit Nice.", kind="plan")
        refs = self.read("Which places have I visited?")
        self.assertEqual({m.id for m in trips}, {k for r in refs for k, _ in r.sources})
        self.assertFalse(self.read("Which book am I reading?"))

    def test_causal_clause_must_explain_the_requested_action(self):
        self.turn("near").record(
            "I joined the astronomy club because my friends in the cycling club urged me to."
        )
        self.turn("quote").record(
            'Sonia said, "I joined the cycling club because it is fun."'
        )
        self.turn("wrong_action").record("我加入了合唱团，因为读书会的朋友邀请我。")
        self.assertFalse(self.read("Why did I join the cycling club?"))
        self.assertFalse(self.read("我为什么加入读书会？"))

    def test_personal_statements_do_not_reuse_questions_or_unrelated_justifications(
        self,
    ):
        self.turn("uncertain").record('I am reading "Moby Dick"?', kind="experience")
        self.turn("travel").record("我去了敦煌吗", kind="experience")
        self.turn("other").record(
            "I joined the cycling club. My friend left because she moved away."
        )
        self.assertFalse(self.read("What book am I reading?"))
        self.assertFalse(self.read("我去过哪些城市？"))
        self.assertFalse(self.read("Why did I join the cycling club?"))
