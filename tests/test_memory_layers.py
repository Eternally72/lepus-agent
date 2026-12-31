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

    def test_user_choices_survive_unrelated_evidence(self):
        a, b = [
            self.turn(topic).record(
                f"我在{topic}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[topic],
                domain="开发",
            )
            for topic in ("青禾", "白鹭")
        ]
        [candidate] = api.profiles(self.store)
        self.assertEqual(candidate.signal, "依赖管理工具=uv")
        self.assertEqual({m.id for m in candidate.sources}, {a.id, b.id})
        self.assertFalse(candidate.active)
        self.assertIn("L2", candidate.describe())
        api.review_profile(self.store, api.MemoryPolicy(), candidate.id, approve=True)
        for i in range(10):
            self.turn(str(i)).record(f"发布记录 {i}", domain="开发")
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
        self.assertFalse(api.profiles(self.store))
        self.turn("other").record(
            "我在银河首选 uv 作为依赖管理工具。",
            aliases=["银河", "工具", "构建"],
            kind="preference",
        )
        [pending] = api.profiles(self.store)
        self.assertIn("L2", pending.describe())
        self.assertEqual(len(pending.sources), 2)
        api.review_profile(self.store, api.MemoryPolicy(), pending.id, approve=False)
        [denied] = api.profiles(self.store)
        self.assertEqual(denied.status, "rejected")
        self.assertFalse(denied.active)

    def test_context_requires_confirmation_two_sources_and_current_versions(self):
        def prepare(limit=2):
            policy = api.MemoryPolicy(
                strategy="cards", retrieval=api.RetrievalConfig(max_sources=limit)
            )
            engine = api.MemoryEngine(self.db, self.home, self.root, "read", policy)
            engine.prepare("依赖管理工具怎么选")
            return engine

        def injected(engine):
            return [ref for ref in engine.context_references() if ref.level == "L2"]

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
            return await api.session_memory(
                policy=api.MemoryPolicy(strategy="cards"),
                home=self.home,
                workspace=self.root,
                now=lambda: at,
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
        self.assertEqual(len(before.notes), 2)
        [candidate] = before.profiles
        self.assertFalse(candidate.active)
        after = asyncio.run(snapshot(5))
        self.assertEqual(len(after.notes), 1)
        self.assertFalse(after.sessions or after.connections or after.profiles)
        with self.assertRaises(ValueError):
            api.review_profile(
                self.store, api.MemoryPolicy(), candidate.id, approve=True
            )

    def test_inspection_never_initializes_an_absent_home_and_obeys_read_policy(self):
        missing = self.root / "missing"
        empty = asyncio.run(api.session_memory(home=missing, workspace=self.root))
        self.assertFalse(
            empty.notes or empty.sessions or empty.connections or empty.profiles
        )
        self.assertFalse(missing.exists())
        with self.assertRaisesRegex(ValueError, "已关闭"):
            asyncio.run(
                api.session_memory(
                    home=self.home,
                    workspace=self.root,
                    policy=api.MemoryPolicy(read="off"),
                )
            )
