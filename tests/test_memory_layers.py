"""Cross-layer behavior through the public memory interfaces."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class MemoryLayerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.store = self.turn("inspect")

    def turn(self, name):
        return api.AtomicStore(self.db, self.root, name)

    def test_inspection_does_not_silently_lose_groups_outside_the_cli_page(self):
        for i in range(22):
            label = f"主题{i}"
            for j in range(2):
                self.turn(f"{i}-{j}").record(
                    f"{label}记录{j}", aliases=[label], domain=f"领域{i}"
                )
        state = asyncio.run(api.memory_layers(home=self.home, workspace=self.root))
        self.assertEqual(len(state.atoms), 44)
        self.assertEqual(len(state.topics), 22)
        self.assertEqual(len(state.domains), 22)
        self.assertEqual(len(api.topics(self.store)), 20)
        self.assertEqual(len(api.domains(self.store)), 20)

    def test_domain_preserves_a_quiet_topic_without_counting_aliases_twice(self):
        for topic, count in (("白鹭", 2), ("青禾", 10)):
            for i in range(count):
                self.turn(f"{topic}-{i}").record(
                    f"{topic}发布了第{i}版。",
                    aliases=[topic, "发布"],
                    domain="开发",
                )
        [domain] = api.domains(self.store)
        self.assertEqual(len({item.id for item in domain.members}), 8)
        self.assertEqual(
            [m.content for m in domain.members[:2]],
            ["青禾发布了第9版。", "白鹭发布了第1版。"],
        )
        self.assertFalse(api.profiles(self.store))

    def test_identical_topic_members_share_one_view_without_losing_domain_evidence(
        self,
    ):
        texts = ["研磨用粗粉。", "水温保持九十度。"]
        for text in texts:
            self.turn(text).record(text, aliases=["咖啡", "法压壶"], domain="冲泡")
        state = asyncio.run(api.memory_layers(home=self.home, workspace=self.root))
        [topic] = state.topics
        self.assertEqual({topic.label, *topic.aliases}, {"咖啡", "法压壶"})
        self.assertIn("法压壶", topic.describe())
        for label in ("咖啡", "法压壶"):
            self.assertEqual(api.topics(self.store, label)[0].members, topic.members)
        [area] = state.domains
        self.assertIn("L1", area.describe())
        for item in topic.members:
            self.assertNotIn(item.content, area.describe())
            self.assertIn(item.id, area.describe())
        engine = api.MemoryEngine(
            self.db, self.home, self.root, "read", api.MemoryPolicy()
        )
        engine.prepare("冲泡有哪些经验？")
        prompt = "\n".join(engine.references())
        for text in texts:
            self.assertEqual(prompt.count(text), 1)
        self.turn("other").record("还有摩卡壶。", aliases=["咖啡"], domain="冲泡")
        changed = asyncio.run(api.memory_layers(home=self.home, workspace=self.root))
        self.assertEqual(len(changed.topics), 2)
        self.assertIn("还有摩卡壶", changed.domains[0].describe())

    def test_same_looking_truncated_topics_keep_distinct_tails(self):
        for name in ("读书", "健身"):
            self.turn(name).record(f"{name}目标", aliases=[name])
        for i in range(8):
            self.turn(str(i)).record(f"周末安排{i}", aliases=["读书", "健身"])
        state = asyncio.run(api.memory_layers(home=self.home, workspace=self.root))
        self.assertEqual(len(state.topics), 2)

    def test_domain_does_not_redirect_to_a_broader_topic(self):
        for note in ("粗磨", "水温"):
            self.turn(note).record(note, aliases=["咖啡"], domain="冲泡")
        unrelated = self.turn("order").record(
            "订购咖啡豆", aliases=["咖啡"], domain="采购"
        )
        [area] = api.domains(self.store, "冲泡")
        self.assertIn("粗磨", area.describe())
        self.assertNotIn("订购", area.describe())
        self.store.archive(unrelated.id, 1)
        [area] = api.domains(self.store, "冲泡")
        self.assertIn("L1", area.describe())

    def test_topic_priority_still_allows_a_new_unclassified_domain_record(self):
        for topic in range(9):
            for i in range(2):
                self.turn(f"{topic}-{i}").record(
                    f"项目{topic}第{i}版", aliases=[f"项目{topic}"], domain="开发"
                )
        newest = self.turn("latest").record("今天发布新版本。", domain="开发")
        [domain] = api.domains(self.store, "开发")
        self.assertEqual(domain.members[0], newest)
        self.assertEqual(len(domain.members), 8)

    def test_shared_project_practice_stays_in_domain_and_tracks_both_versions(self):
        a, b = [
            self.turn(topic).record(
                f"{topic}的测试框架是 pytest。",
                kind="decision",
                aliases=[topic],
                domain="开发",
            )
            for topic in ("青禾", "白鹭")
        ]
        [domain] = api.domains(self.store)
        [pattern] = domain.patterns
        self.assertEqual(pattern.statement, "测试框架=pytest")
        self.assertEqual(set(pattern.sources), {a, b})
        self.assertIn("测试框架=pytest", domain.describe())
        for source in (a, b):
            self.assertIn(source.id, domain.describe())
            self.assertNotIn(source.content, domain.describe())
        self.assertIn(b.content, domain.describe(exclude=(a.id,)))
        self.assertNotIn("测试框架=pytest", domain.describe(exclude=(a.id,)))
        self.assertNotIn("测试框架=pytest", domain.describe(limit=1))
        self.assertFalse(api.profiles(self.store))
        self.store.revise(b.id, 1, "白鹭的测试框架是 unittest。", correction=True)
        [current] = api.domains(self.store)
        self.assertFalse(current.patterns)
        self.assertNotIn("测试框架=pytest", current.describe())

    def test_different_scopes_and_a_temporary_choice_do_not_form_a_pattern(self):
        for name, shared in (("青禾", False), ("白鹭", True), ("临时项目", False)):
            self.turn(name).record(
                f"我在{name}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[name, "工具"],
                global_scope=shared,
                domain="开发",
            )
        [topic] = api.topics(self.store)
        [domain] = api.domains(self.store)
        for group in (topic, domain):
            self.assertNotIn("白鹭", group.describe())
        self.assertFalse(domain.patterns)
        self.assertFalse(api.profiles(self.store))

    def test_domain_suggests_personal_choices_and_approval_survives_clipping(self):
        a, b = [
            self.turn(topic).record(
                f"我在{topic}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[topic],
                domain="开发",
            )
            for topic in ("青禾", "白鹭")
        ]
        self.assertFalse(api.topics(self.store))
        [candidate] = api.profiles(self.store)
        self.assertEqual(candidate.signal, "依赖管理工具=uv")
        self.assertEqual({m.id for m in candidate.sources}, {a.id, b.id})
        self.assertFalse(candidate.active)
        self.assertIn("L2", candidate.describe())
        api.review_profile(self.store, api.MemoryPolicy(), candidate.id, approve=True)
        for i in range(10):
            self.turn(str(i)).record(f"发布记录 {i}", domain="开发")
        [domain] = api.domains(self.store)
        self.assertFalse(domain.patterns)
        [approved] = api.profiles(self.store)
        self.assertTrue(approved.active)
        self.assertEqual(approved.sources, candidate.sources)
        self.assertEqual(self.store.get(a.id).signal, "")
        self.store.revise(b.id, 1, "白鹭使用 uv 是团队要求。", correction=True)
        self.assertFalse(api.profiles(self.store))

    def test_mixed_profile_rechecks_corrected_versions_and_survives_the_chat_path(self):
        def choose(project, signal=""):
            return self.turn(project).record(
                f"我在{project}选择 uv 作为依赖管理工具。",
                kind="decision",
                signal=signal,
                aliases=[project, "依赖管理", "uv"],
            )

        first = choose("白杨", "dependency_manager=uv")
        second = choose("星云")
        [candidate] = api.profiles(self.store)
        self.assertFalse(candidate.active)
        self.assertEqual(candidate.signal, "依赖管理工具=uv")
        api.review_profile(self.store, api.MemoryPolicy(), candidate.id, approve=True)
        [approved] = api.profiles(self.store, discover=False)
        self.assertTrue(approved.active)
        self.assertEqual(set(approved.sources), {first, second})
        self.store.revise(second.id, 1, "星云使用 uv 是项目要求。", correction=True)
        self.assertFalse(api.profiles(self.store))
        third = choose("晨光")
        [pending] = api.profiles(self.store)
        self.assertFalse(pending.active)
        self.assertEqual(set(pending.sources), {first, third})
        self.assertTrue(api.profiles(self.store, "依赖管理工具=poetry")[0].conflict)
        self.assertEqual(self.store.get(first.id).signal, "dependency_manager=uv")

    def test_signal_and_topic_paths_cannot_resurrect_a_rejected_claim(self):
        for i, project in enumerate(("白杨", "星云", "晨光", "江河")):
            self.turn(project).record(
                f"我在{project}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[project, "依赖管理"],
                domain="软件开发",
                signal="dependency_manager=uv" if i % 2 == 0 else "",
            )
            if i == 1:
                [mixed] = api.profiles(self.store)
                api.review_profile(
                    self.store, api.MemoryPolicy(), mixed.id, approve=False
                )
        [denied] = api.profiles(self.store)
        self.assertEqual(denied.status, "rejected")
        self.assertFalse(denied.active)

    def test_topic_can_nominate_without_domain_but_not_from_one_turn(self):
        for topic in ("青禾", "白鹭"):
            self.turn("one").record(
                f"我在{topic}选择 uv 作为依赖管理工具。",
                aliases=[topic, "工具", "构建"],
                kind="decision",
            )
        self.assertEqual(len(api.topics(self.store)), 2)
        self.assertFalse(api.profiles(self.store))
        self.turn("other").record(
            "我在银河首选 uv 作为依赖管理工具。",
            aliases=["银河", "工具", "构建"],
            kind="preference",
        )
        self.assertFalse(api.domains(self.store))
        [pending] = api.profiles(self.store)
        self.assertIn("L1", pending.describe())
        self.assertEqual(len(pending.sources), 2)
        api.review_profile(self.store, api.MemoryPolicy(), pending.id, approve=False)
        [denied] = api.profiles(self.store)
        self.assertEqual(denied.status, "rejected")
        self.assertFalse(denied.active)

    def test_context_requires_confirmation_two_sources_and_current_versions(self):
        def prepare(limit=2):
            policy = api.MemoryPolicy(retrieval=api.RetrievalConfig(max_sources=limit))
            engine = api.MemoryEngine(self.db, self.home, self.root, "read", policy)
            engine.prepare("依赖管理工具怎么选")
            return engine

        def injected(engine):
            return [ref for ref in engine.context_references() if ref.level == "L3"]

        sources = [
            self.turn(name).record(
                f"我在{name}选择 uv 作为依赖管理工具。",
                aliases=[name, "构建"],
                kind="decision",
                domain="开发",
            )
            for name in ("青禾", "白鹭")
        ]
        before = prepare()
        self.assertFalse(injected(before))
        [pending] = api.profiles(self.store)
        api.review_profile(self.store, api.MemoryPolicy(), pending.id, approve=True)
        self.assertFalse(injected(before))
        self.assertFalse(injected(prepare(1)))
        live = prepare()
        [reference] = injected(live)
        self.assertEqual(set(reference.sources), {(m.id, m.version) for m in sources})
        self.store.forget(sources[0].id, sources[0].version)
        self.assertFalse(injected(live))
        self.assertFalse(api.profiles(self.store))

    def test_async_inspection_is_scoped_read_only_and_never_a_write_source(self):
        async def snapshot(at):
            return await api.memory_layers(
                home=self.home, workspace=self.root, now=lambda: at
            )

        for i, name in enumerate(("白鹭", "青禾")):
            self.turn(name).record(
                f"我在{name}选择 uv 作为依赖管理工具。",
                aliases=[name, "工具"],
                kind="decision",
                domain="开发",
                valid_from=1,
                valid_until=5 if i else None,
            )
        api.AtomicStore(self.db, self.root / "other", "other").record("不可见的数据")
        before = asyncio.run(snapshot(4))
        self.assertEqual(len(before.atoms), 2)
        self.assertEqual([t.label for t in before.topics], ["工具"])
        self.assertEqual([d.label for d in before.domains], ["开发"])
        [candidate] = before.profiles
        self.assertFalse(candidate.active)
        after = asyncio.run(snapshot(5))
        self.assertEqual(len(after.atoms), 1)
        self.assertFalse(after.topics or after.domains or after.profiles)
        with self.assertRaises(ValueError):
            api.review_profile(
                self.store, api.MemoryPolicy(), candidate.id, approve=True
            )

    def test_inspection_never_initializes_an_absent_home_and_obeys_read_policy(self):
        missing = self.root / "missing"
        empty = asyncio.run(api.memory_layers(home=missing, workspace=self.root))
        self.assertFalse(empty.atoms or empty.topics or empty.domains or empty.profiles)
        self.assertFalse(missing.exists())
        with self.assertRaisesRegex(ValueError, "已关闭"):
            asyncio.run(
                api.memory_layers(
                    home=self.home,
                    workspace=self.root,
                    policy=api.MemoryPolicy(read="off"),
                )
            )
