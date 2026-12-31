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
        self.policy = api.MemoryPolicy(strategy="cards")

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
        self.assertNotIn("L2", {r.level for r in refs})
        self.assertIn(
            "编辑器=Vim",
            " ".join(r.content for r in self.read("我偏好的编辑器是什么？")),
        )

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

    def test_named_project_beats_unrelated_matches_on_requested_fields(self):
        self.policy = api.MemoryPolicy(
            strategy="cards", retrieval=api.RetrievalConfig(max_sources=2)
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
        self.policy = api.MemoryPolicy(strategy="cards", graph="auto")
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

    def test_why_can_also_follow_an_explicit_cause_at_current_version(self):
        self.policy = api.MemoryPolicy(
            strategy="cards", graph="auto", retrieval=api.RetrievalConfig(max_sources=2)
        )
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
