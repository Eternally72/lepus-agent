import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application.runtime import open_session
from lepus_agent.memory.domains import domains
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.profiles import (
    declare,
    describe_profiles,
    profiles,
    review_profile,
)
from lepus_agent.memory.store import AtomicStore
from lepus_agent.tools.memory import atomic_tools

SIGNAL = "依赖管理=uv"


class UpperMemoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "s")).db
        self.a = AtomicStore(self.db, self.root, "one")
        self.b = AtomicStore(self.db, self.root, "two")
        self.other = AtomicStore(self.db, self.root / "other", "three")
        self.policy = MemoryPolicy()

    def pair(self, signal=SIGNAL, **kwargs):
        return (
            self.a.record(f"用 {signal} 管理脚本", signal=signal, **kwargs),
            self.b.record(f"新项目选择 {signal}", signal=signal, **kwargs),
        )

    def test_domain_deduplicates_topics_content_and_turns(self):
        first = self.a.record("用 uv", domain="Python", aliases=["脚本", "依赖"])
        self.b.record("用 UV", domain="python", aliases=["工具"])
        self.assertFalse(domains(self.a))
        second = self.a.record("使用 ruff", domain="PYTHON", aliases=["检查"])
        [group] = domains(self.a, "Python")
        self.assertEqual(group.count, 2)
        self.assertIn("检查", group.describe())
        self.assertFalse(domains(self.other))
        self.b.forget(second.id, 1)
        self.assertFalse(domains(self.a))
        self.a.revise(first.id, 1, "不再使用", domain="项目", correction=True)
        self.assertFalse(domains(self.a))

    def test_separate_scope_and_expiry(self):
        self.a.record("项目约定", domain="开发", signal=SIGNAL, valid_from=1)
        self.b.record(
            "个人经验", domain="开发", signal=SIGNAL, global_scope=True, valid_from=1
        )
        self.assertFalse(domains(self.a))
        self.assertFalse(profiles(self.a))
        self.b.record(
            "临时选择", domain="开发", signal=SIGNAL, valid_from=1, valid_until=10
        )
        with patch("lepus_agent.memory.store.time", return_value=9):
            self.assertEqual(len(domains(self.a)), 1)
            self.assertEqual(len(profiles(self.a)), 1)
            self.assertFalse(profiles(self.other))
        self.assertFalse(domains(self.a))
        self.assertFalse(profiles(self.a))

    def test_one_turn_or_replayed_text_cannot_confirm_itself(self):
        for text in ["用 uv", "选择 uv"]:
            self.a.record(text, signal=SIGNAL, domain="开发")
        self.assertFalse(profiles(self.a))
        self.assertFalse(domains(self.a))
        self.b.record("用 uv", signal=SIGNAL, domain="开发")
        [item] = profiles(self.a)
        self.assertEqual(item.status, "inferred")
        self.assertFalse(item.active)
        self.assertEqual(len(item.sources), 2)

    def test_confirmation_is_bound_to_exact_sources_and_must_be_current(self):
        first, second = self.pair()
        [pending] = profiles(self.a)
        for policy in (MemoryPolicy(read="off"), MemoryPolicy(write="off")):
            with self.assertRaises(ValueError):
                review_profile(self.a, policy, pending.id, approve=True)
        with self.assertRaises(ValueError):
            review_profile(self.other, self.policy, pending.id, approve=True)
        review_profile(self.a, self.policy, pending.id, approve=True)
        [confirmed] = profiles(self.a)
        self.assertTrue(confirmed.active)
        self.assertEqual(confirmed.status, "confirmed")
        third = AtomicStore(self.db, self.root, "three")
        third.record("使用 uv 工具", signal=SIGNAL)
        self.assertEqual(profiles(self.a), [confirmed])
        self.a.archive(first.id, 1)
        [replacement] = profiles(self.a)
        self.assertFalse(replacement.active)
        self.a.revise(second.id, 1, "纠正后的原话", correction=True)
        self.assertFalse(profiles(self.a))
        with self.assertRaises(ValueError):
            review_profile(self.a, self.policy, replacement.id, approve=True)
        self.a.forget(first.id, 1)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM profile_reviews").fetchone()[0], 0
        )
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_rejection_survives_repetition_and_does_not_remove_atoms(self):
        first, _ = self.pair()
        [item] = profiles(self.a)
        review_profile(self.a, self.policy, item.id, approve=False)
        self.a.record("再用 uv", signal=SIGNAL)
        [rejected] = profiles(self.a)
        self.assertEqual(rejected.status, "rejected")
        self.assertFalse(rejected.active)
        self.assertNotIn(SIGNAL, describe_profiles([rejected]))
        self.assertEqual(self.a.get(first.id), first)
        with self.assertRaises(ValueError):
            review_profile(self.a, self.policy, item.id, approve=True)
        declare(self.a, SIGNAL)
        self.assertEqual([p.signal for p in profiles(self.a) if p.active], [SIGNAL])

    def test_declarations_are_versioned_and_handwritten_keys_win(self):
        first = declare(self.a, "语言=中文", shared=True)
        self.assertTrue(profiles(self.other)[0].active)
        next_item = declare(self.b, "语言=英文", shared=True)
        self.assertEqual(first.id, next_item.id)
        self.assertEqual(next_item.version, 2)
        self.assertEqual(
            self.a.get(first.id, history=True, version=1).content, "语言=中文"
        )
        declare(self.b, "语言=日语")
        self.assertEqual(
            [p.signal for p in profiles(self.a) if p.active], ["语言=日语"]
        )
        self.assertEqual(
            [p.signal for p in profiles(self.other) if p.active], ["语言=英文"]
        )
        for line in ("语言=中文", "- 语言：中文", "语言: 中文"):
            self.assertFalse(any(p.active for p in profiles(self.a, line)))
        with self.assertRaisesRegex(ValueError, "declare"):
            self.a.revise(first.id, 2, "绕过声明", allow_global=True)

    def test_conflicting_suggestions_are_not_silently_resolved(self):
        self.pair()
        self.pair("依赖管理=pip")
        for p in profiles(self.a):
            review_profile(self.a, self.policy, p.id, approve=True)
        conflicts = profiles(self.a)
        self.assertTrue(all("冲突" in p.conflict and not p.active for p in conflicts))
        review_profile(self.a, self.policy, conflicts[0].id, approve=False)
        self.assertEqual(sum(p.active for p in profiles(self.a)), 1)

    def engine(self, query, policy=DEFAULT_POLICY):
        engine = MemoryEngine(self.db, self.home, self.root, "new", policy)
        engine.prepare(query)
        return engine

    def test_injection_and_recheck_of_domains_and_profiles(self):
        a, b = self.pair(domain="开发")
        before = self.engine("开发怎么做")
        text = "\n".join(before.references())
        self.assertIn("L2 · 开发", text)
        self.assertNotIn("L3 ·", text)
        [item] = profiles(self.a)
        review_profile(self.a, self.policy, item.id, approve=True)
        self.assertNotIn("L3 ·", str(before.references()))
        live = self.engine("开发怎么做")
        text = "\n".join(live.references())
        self.assertIn("L3 ·", text)
        self.assertEqual(text.count(SIGNAL), 1)
        self.assertIn(a.id, text)
        self.assertIn(b.id, text)
        self.a.forget(a.id, 1)
        self.assertNotIn(a.id, str(live.references()))
        self.assertNotIn(a.id, str(before.references()))

    def test_handwritten_entry_beats_declaration_even_for_direct_hits(self):
        declare(self.a, "回答语言=英文")
        old = self.engine("回答语言")
        self.assertIn("回答语言=英文", str(old.references()))
        path = self.home / "memories/USER.md"
        path.parent.mkdir()
        source = "- 回答语言：中文\n"
        path.write_text(source)
        self.assertNotIn("英文", str(old.references()))
        text = "\n".join(self.engine("回答语言").references())
        self.assertNotIn("英文", text)
        self.assertIn("回答语言：中文", text)
        self.assertEqual(path.read_text(), source)
        self.assertFalse(profiles(self.a, source)[0].active)

    def test_manual_search_excludes_pending_or_revoked_inference(self):
        self.pair(domain="开发")
        engine = self.engine("开发", MemoryPolicy(read="manual"))
        self.assertEqual(engine.references(), [])
        [search, write] = atomic_tools(engine)
        self.assertNotIn(SIGNAL, search.handler("profile:"))
        self.assertIn("L2 · 开发", search.handler("domain:开发"))
        with self.assertRaises(ValueError):
            search.handler("profile:", history=True)
        [pending] = profiles(self.a)
        review_profile(self.a, self.policy, pending.id, approve=True)
        self.assertIn(SIGNAL, search.handler("profile:依赖管理"))
        [confirmed] = profiles(self.a)
        review_profile(self.a, self.policy, confirmed.id, approve=False)
        self.assertNotIn(SIGNAL, search.handler("profile:"))
        self.assertNotIn("declared", write.definition.parameters["properties"])
        off = self.engine("开发", MemoryPolicy("off", "off"))
        self.assertFalse(off.references())
        self.assertFalse(atomic_tools(off))
