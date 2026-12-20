"""Approval of a natural-language change needs a specific project and version."""

import json
import sqlite3
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api

REVIEW = api.MemoryPolicy(write="review")
OLD = "银杏流水线的主分支叫作 frost-v2。"
NEW = "银杏流水线的主分支已经改名为 fern-v5，老名称已停用。"
FIX = "更正，银杏流水线的主分支应为 fern-v6。"
DAY = 86400


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.home = self.root / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.day = 0
        self.events = []
        self.store = api.AtomicStore(self.db, self.workspace, "host", now=self.now)
        self.transacting = []

    def now(self):
        return self.day * DAY

    def observe(self, event):
        self.events.append(event)
        self.transacting.append(self.db.in_transaction)

    def pending(self):
        return api.pending(self.db, self.workspace, REVIEW, now=self.now)

    async def extract(self, text, *, read="auto", duplicate=False, **kwargs):
        entry = {"content": text, "evidence": text, "kind": "fact", **kwargs}
        entries = [entry, entry] if duplicate else [entry]
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage("收到"),
                    api.AssistantMessage(json.dumps({"candidates": entries})),
                ]
            )
        )
        await api.run_agent(
            text,
            provider,
            home=self.home,
            workspace=self.workspace,
            memory_policy=replace(REVIEW, read=read),
            now=self.now,
            on_trace=self.observe,
        )
        self.assertEqual(provider.complete.await_count, 2)
        request = provider.complete.await_args.args[0]
        self.assertEqual(len(request), 2)
        self.assertEqual(request[-1].content, text)
        event = next(e for e in reversed(self.events) if e.kind == "memory.extraction")
        self.assertEqual(event.data["count"], 1)
        self.assertEqual(event.data["noops"], int(duplicate))
        key = event.data["proposals"][0]["candidate_id"]
        return next(c for c in self.pending() if c.id == key)

    def decide(self, item, approve=True, **kwargs):
        return api.decide(
            self.db,
            self.workspace,
            REVIEW,
            item.id,
            approve=approve,
            now=self.now,
            on_trace=self.observe,
            **kwargs,
        )

    def revise(self, item, action):
        return self.decide(
            item,
            action=action,
            target_memory_id=item.target_memory_id,
            target_version=item.target_version,
        )

    async def test_rename_then_correction_preserve_timeline_and_provenance(self):
        first = await self.extract(OLD, topics=["银杏流水线"])
        self.assertEqual(first.action, "add")
        old = self.decide(first)
        self.day = 1
        change = await self.extract(NEW, content="银杏流水线的主分支为 fern-v5。")
        self.assertEqual(change.action, "update")
        self.assertIn(OLD, change.details())
        self.assertIn("fern-v5", change.details())
        self.assertEqual(change.decision.versions, ((old.id, 1),))
        with self.assertRaises(ValueError):
            self.decide(change)
        self.assertEqual(self.store.get(old.id).version, 1)
        updated = self.revise(change, "update")
        self.assertEqual(
            (updated.id, updated.version, updated.valid_from), (old.id, 2, DAY)
        )
        self.assertEqual(updated.aliases, old.aliases)
        self.assertEqual(self.store.sources(updated), [change.turn_id])
        self.assertEqual(self.store.get(old.id, at=0).content, OLD)
        self.assertEqual(
            [h.memory.version for h in api.recall(self.store, "银杏流水线").hits], [2]
        )
        self.day = 14
        fix = await self.extract(FIX)
        self.assertEqual(fix.action, "correct")
        corrected = self.revise(fix, "correct")
        self.assertEqual(
            (corrected.id, corrected.version, corrected.valid_from), (old.id, 3, DAY)
        )
        self.assertEqual(self.store.get(old.id, at=DAY), corrected)
        self.assertEqual(
            self.store.get(old.id, history=True, version=2).status(), "corrected"
        )
        self.assertEqual(self.store.get(old.id, at=0).content, OLD)
        self.assertFalse(self.pending())
        self.assertFalse(any(self.transacting))
        trace = json.dumps([asdict(e) for e in self.events], ensure_ascii=False)
        for text in ("银杏", "frost-v2", "fern-v5"):
            self.assertNotIn(text, trace)
        self.assertEqual(self.events[-1].data["action"], "correct")
        self.assertEqual(self.events[-1].data["targets"], ((old.id, 2),))

    async def test_same_text_attaches_evidence_without_replacing_metadata(self):
        original = self.store.record(
            OLD, aliases=["构建"], confidence=0.6, domain="研发"
        )
        candidate = await self.extract(OLD, topics=["银杏"], duplicate=True)
        self.assertEqual(candidate.action, "merge")
        result = self.decide(candidate)
        self.assertEqual(result, original)
        self.assertCountEqual(self.store.sources(result), ["host", candidate.turn_id])
        self.assertEqual(self.store.recent(history=True), [original])
        with self.assertRaises(ValueError):
            self.decide(candidate)
        self.assertEqual(
            self.db.execute(
                "SELECT content,evidence,proposal,review_digest FROM memory_candidates"
            ).fetchone(),
            (None, None, None, None),
        )

    async def test_same_slot_and_value_merge_but_identifiers_are_case_sensitive(self):
        old = self.decide(await self.extract(OLD))
        duplicate = await self.extract("银杏流水线的主分支是 frost-v2。")
        self.assertEqual(duplicate.action, "merge")
        self.assertEqual(self.decide(duplicate), old)
        different = await self.extract("银杏流水线的主分支是 FROST-v2。")
        self.assertEqual(different.action, "conflict")
        self.decide(different, approve=False)
        self.store.forget(old.id, 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM memory_claims").fetchone())

    async def test_fact_and_decision_can_share_evidence_for_the_same_value(self):
        old = self.store.record(
            "海棠工程的归档格式是tar。", domain="归档", confidence=0.6
        )
        item = await self.extract(
            "海棠工程继续使用 tar 作为归档格式。",
            kind="decision",
            entity="海棠工程",
            attribute="归档格式",
            value="tar",
            domain="开发",
        )
        self.assertEqual(item.action, "merge")
        self.assertEqual(item.targets, (old,))
        self.assertEqual(self.store.sources(old), ["host"])
        self.assertEqual(self.decide(item), old)
        self.assertCountEqual(self.store.sources(old), ["host", item.turn_id])
        self.assertEqual(self.store.recent(history=True), [old])

        decision = self.decide(await self.extract(OLD, kind="decision"))
        repeated = await self.extract("银杏流水线的主分支是 frost-v2。")
        self.assertEqual(repeated.action, "merge")
        self.assertEqual(self.decide(repeated), decision)
        self.assertEqual(self.store.get(decision.id).kind, "decision")

    async def test_kind_tolerance_is_limited_to_unambiguous_matching_claims(self):
        old = self.store.record("海棠工程的归档格式是tar。")
        for text, kind, signal in (
            ("海棠工程的归档格式是TAR。", "decision", ""),
            ("海棠工程的归档格式是tar。", "plan", ""),
            ("海棠工程的归档格式是tar，我偏好 tar。", "decision", "归档=tar"),
        ):
            with self.subTest(text=text):
                item = await self.extract(text, kind=kind, signal=signal)
                self.assertEqual(item.action, "conflict")
                self.decide(item, approve=False)
        other = self.store.record("海棠工程的归档格式是zip。")
        ambiguous = await self.extract("海棠工程的归档格式是tar。", kind="decision")
        self.assertEqual(ambiguous.action, "conflict")
        self.assertCountEqual(ambiguous.targets, [old, other])
        self.assertEqual(self.store.sources(old), ["host"])

    async def test_conditional_prefix_cannot_shorten_a_project_name(self):
        old = self.store.record("若水工程的归档格式是tar。")
        other = await self.extract("水工程的归档格式是tar。", kind="decision")
        self.assertEqual(other.action, "add")
        self.assertFalse(other.targets)
        self.decide(other, approve=False)
        change = await self.extract("若水工程的归档格式调整为zip。")
        self.assertEqual(change.action, "update")
        self.assertEqual(change.targets, (old,))

    async def test_late_approval_rechecks_new_competing_fact(self):
        a = await self.extract(OLD)
        self.day = 1
        b = await self.extract(NEW)
        self.assertEqual(b.action, "add")
        self.decide(a)
        with self.assertRaises(ValueError):
            self.decide(b)
        (latest,) = self.pending()
        self.assertEqual(latest.action, "update")
        self.decide(latest, approve=False)
        self.assertEqual(len(self.store.recent()), 1)

    async def test_conflict_does_not_trust_model_target_or_overwrite_another_scope(
        self,
    ):
        other = api.AtomicStore(self.db, self.root / "other", "other", now=self.now)
        foreign = other.record(OLD)
        shared = self.store.record(OLD, global_scope=True)
        unrelated = self.store.record("银杏流水线的发布频道叫作 frost-v2。")
        private = self.store.record(OLD)
        self.day = 1
        candidate = await self.extract(
            "银杏流水线的主分支是 twig-v3。",
            action="correct",
            target_memory_id=foreign.id,
            target_version=1,
            entity="不相关",
            attribute="发布频道",
            value="v3",
        )
        self.assertEqual(candidate.action, "conflict")
        self.assertEqual(candidate.targets, (private,))
        self.assertNotIn(foreign.id, repr(self.events))
        extraction = next(e for e in self.events if e.kind == "memory.extraction")
        for key in (shared.id, foreign.id, unrelated.id):
            self.assertNotIn(key, candidate.describe())
            self.assertNotIn(key, repr(extraction))
            with self.assertRaises(ValueError):
                self.decide(
                    candidate, action="correct", target_memory_id=key, target_version=1
                )
        for action in (None, "add", "merge", "update", "correct", "overwrite"):
            with self.assertRaises(ValueError):
                self.decide(candidate, action=action)
        self.assertEqual(self.revise(candidate, "update").id, private.id)
        self.assertEqual(other.get(foreign.id), foreign)
        self.assertEqual(self.store.get(shared.id), shared)

    async def test_quote_bound_fields_support_unstructured_schedules(self):
        initial = await self.extract(
            "晨雾小组原来约定每周二举行评审会。",
            entity="晨雾小组",
            attribute="评审会",
            value="每周二",
        )
        old = self.decide(initial)
        self.day = 1
        new = await self.extract(
            "晨雾小组评审会从今天起改为每周四，原先的安排作废。",
            entity="晨雾小组",
            attribute="评审会",
            value="每周四",
        )
        self.assertEqual(new.action, "update")
        self.assertEqual(new.target_memory_id, old.id)
        item = self.revise(new, "update")
        self.assertIn("每周四", item.content)
        self.assertEqual(len(self.store.recent()), 1)
        self.assertEqual(self.store.get(old.id, at=0).content, initial.content)

    async def test_adjusted_location_requires_review_of_the_same_version(self):
        initial = self.store.record("青松计划的交付地点是江北馆。")
        self.day = 1
        change = await self.extract(
            "青松计划的交付地点调整至松涛馆，原安排取消。",
            content="青松计划的交付地点已调整至松涛馆。",
            kind="decision",
            entity="青松计划",
            attribute="交付地点",
            value="松涛馆",
        )
        self.assertEqual(change.action, "update")
        self.assertEqual(change.decision.versions, ((initial.id, 1),))
        with self.assertRaises(ValueError):
            self.decide(change)
        self.assertEqual(self.store.get(initial.id), initial)
        revised = self.revise(change, "update")
        self.assertEqual((revised.id, revised.version), (initial.id, 2))
        self.assertEqual(self.store.get(initial.id, at=0).content, initial.content)

    async def test_adjustment_wording_without_structured_fields(self):
        old = self.store.record("青松计划的交付地点是江北馆。")
        for verb in ("调整至", "已调整到", "调整为"):
            with self.subTest(verb=verb):
                proposal = await self.extract(f"青松计划的交付地点{verb}松涛馆。")
                self.assertEqual(proposal.action, "update")
                self.assertEqual(proposal.targets, (old,))
                self.decide(proposal, approve=False)

    async def test_uncertain_or_negated_change_does_not_suggest_update(self):
        old = self.store.record("青松计划的交付地点是江北馆。")
        for text in (
            "如果青松计划的交付地点调整至松涛馆，通知我。",
            "青松计划的交付地点并未调整至松涛馆。",
            "青松计划的交付地点没有改为松涛馆。",
            "青松计划的交付地点计划调整到松涛馆。",
            "青松计划的交付地点调整为松涛馆了吗？",
        ):
            with self.subTest(text=text):
                item = await self.extract(
                    text, entity="青松计划", attribute="交付地点", value="松涛馆"
                )
                self.assertEqual(item.action, "conflict")
                self.assertEqual(item.targets, (old,))
                with self.assertRaises(ValueError):
                    self.decide(item)
                self.decide(item, approve=False)
        self.assertEqual(self.store.get(old.id), old)

    async def test_tentative_claims_cannot_revise_or_corroborate_existing_facts(self):
        old = self.store.record("云杉计划的库房是东区。")
        for text, value in (
            ("不要把云杉计划的库房调整到西区。", "西区"),
            ("云杉计划的库房暂未正式迁至西区。", "西区"),
            ("云杉计划的库房准备改为西区。", "西区"),
            ("云杉计划的库房迁至西区了吗", "西区"),
            ("云杉计划的库房还是东区吗？", "东区"),
            ("云杉计划的库房不是东区。", "东区"),
            ("我没有说云杉计划的库房是东区。", "东区"),
            ("云杉计划的库房其实是西区吗？", "西区"),
        ):
            for structured in (True, False):
                with self.subTest(text=text, structured=structured):
                    hints = {"entity": "云杉计划", "attribute": "库房", "value": value}
                    item = await self.extract(text, **(hints if structured else {}))
                    self.assertEqual(item.action, "conflict")
                    self.assertEqual(item.targets, (old,))
                    with self.assertRaises(ValueError):
                        self.decide(item)
                    self.decide(item, approve=False)
        self.assertEqual(self.store.get(old.id), old)
        self.assertEqual(self.store.sources(old), ["host"])

    async def test_cropped_quote_cannot_hide_a_denial_or_question(self):
        old = self.store.record(OLD)
        statement = OLD.rstrip("。")
        for prompt in (f"我没说{OLD}", f"{statement}吗？", f"I never said {OLD}"):
            with self.subTest(prompt=prompt):
                item = await self.extract(prompt, evidence=statement, content=OLD)
                self.assertEqual(item.action, "conflict")
                self.assertEqual(item.targets, (old,))
                self.decide(item, approve=False)
        item = await self.extract(
            f"完成了吗？{OLD}需要提醒谁？", evidence=OLD, content=OLD
        )
        self.assertEqual(item.action, "merge")

    async def test_english_negation_cannot_supply_a_confirming_source(self):
        old = self.store.record("Raven's port is 9000.")
        item = await self.extract(
            "Raven's port is not 9000.", entity="Raven", attribute="port", value="9000"
        )
        self.assertEqual(item.action, "conflict")
        self.assertEqual(item.targets, (old,))
        with self.assertRaises(ValueError):
            self.decide(item)
        self.assertEqual(self.store.sources(old), ["host"])

    async def test_discourse_and_short_quotes_preserve_review_intent(self):
        old = self.store.record("我刚核对过，青石站 ZX83K9 的库房定在东楼。")
        for prompt, expected in (
            ("再确认一下，青石站 ZX83K9 的库房仍然是东楼。", "merge"),
            ("我这边记的是青石站 ZX83K9 的库房是北楼。", "conflict"),
            ("从现在起，青石站 ZX83K9 的库房就用北楼。", "update"),
            ("青石站 ZX83K9 的库房从现在起改为北楼。", "update"),
            ("我之前写反了，正确的青石站 ZX83K9 的库房是北楼。", "correct"),
            ("我之前说错了，青石站 ZX83K9 的库房一直是北楼。", "correct"),
            ("青石站 ZX83K9 的库房可能改为北楼。", "conflict"),
        ):
            with self.subTest(prompt=prompt):
                proposal = await self.extract(prompt)
                self.assertEqual(proposal.action, expected)
                self.assertEqual(proposal.targets, (old,))
                self.decide(proposal, approve=False)
        quote = "青石站 ZX83K9 的库房是北楼。"
        corrected = await self.extract(
            "之前登记时填错了，" + quote,
            content=quote,
            evidence=quote,
            entity="青石站 ZX83K9",
            attribute="库房",
            value="北楼",
        )
        self.assertEqual(corrected.action, "correct")
        self.assertIn("填错", corrected.evidence)
        self.decide(corrected, approve=False)
        other = await self.extract("青石站 ZX83K90 的库房现在是北楼。")
        self.assertEqual(other.action, "add")

    async def test_equal_slot_does_not_borrow_another_statements_correction(self):
        old = self.store.record("岩石站的库房是东楼。")
        quote = "岩石站的库房是西楼。"
        item = await self.extract("行程写错了。" + quote, content=quote, evidence=quote)
        self.assertEqual(item.action, "conflict")
        self.assertEqual(item.targets, (old,))

    async def test_pending_conflict_cannot_turn_into_a_confident_answer(self):
        old = self.decide(await self.extract(OLD, topics=["银杏流水线"]))
        item = await self.extract("银杏流水线的主分支是 olive-v4。")
        self.assertEqual(item.action, "conflict")
        engine = api.MemoryEngine(
            self.db,
            self.home,
            self.workspace,
            "q",
            api.MemoryPolicy(),
            now=self.now,
            on_trace=self.observe,
        )
        engine.prepare("银杏流水线的主分支是什么？")
        refs = engine.context_references()
        self.assertFalse(any(r.sources for r in refs))
        self.assertNotIn("frost-v2", str(engine.references()))
        self.assertNotIn("olive-v4", str(engine.references()))
        self.assertIn("冲突", str(engine.references()))
        self.assertEqual(self.store.get(old.id), old)
        self.assertEqual(len(self.store.sources(old)), 1)
        self.assertNotIn(item.turn_id, self.store.sources(old))
        self.decide(item, approve=False)
        self.assertIn("frost-v2", str(engine.references()))

    async def test_questions_do_not_suppress_accepted_facts(self):
        old = self.store.record(OLD)
        item = await self.extract("银杏流水线的主分支改为 maple-v1 了吗？")
        self.assertEqual(item.action, "conflict")
        engine = api.MemoryEngine(
            self.db, self.home, self.workspace, "q", REVIEW, now=self.now
        )
        engine.prepare("银杏流水线的主分支")
        self.assertEqual(engine.context_references()[0].sources, ((old.id, 1),))

    async def test_explicit_prior_state_never_replays_a_correction(self):
        item = self.store.record("山石组的归档点是东楼。", aliases=["山石组"])
        self.day = 1
        revised = self.store.revise(
            item.id, 1, "山石组的归档点是北楼。", correction=True
        )
        self.day = 2
        current = self.store.revise(item.id, 2, "山石组的归档点是南楼。")
        engine = api.MemoryEngine(
            self.db,
            self.home,
            self.workspace,
            "ask",
            REVIEW,
            now=self.now,
            on_trace=self.observe,
        )
        for question in (
            "山石组变更前的归档点是哪里？",
            "Where was 山石组 before the change?",
        ):
            engine.prepare(question)
            refs = engine.context_references()
            self.assertEqual([r.sources for r in refs], [((item.id, revised.version),)])
            self.assertIn("北楼", refs[0].content)
            self.assertIn("历史", refs[0].content)
            self.assertNotIn("东楼", refs[0].content)
            self.assertNotIn("南楼", refs[0].content)
            self.assertEqual(engine.planned[0]["sources"], refs[0].sources)
        engine.prepare("之前提到的山石组归档点现在在哪？")
        self.assertEqual(
            engine.context_references()[0].sources, ((item.id, current.version),)
        )
        engine.prepare("山石组调整之前的归档点")
        self.store.archive(item.id, 3)
        self.assertFalse(engine.context_references())

    async def test_ambiguous_targets_require_explicit_selection(self):
        old = self.store.record(OLD)
        another = self.store.record("银杏流水线的主分支叫作 olive-v4。")
        self.day = 1
        item = await self.extract(NEW)
        self.assertEqual(item.action, "conflict")
        self.assertIsNone(item.target_memory_id)
        with self.assertRaises(ValueError):
            self.revise(item, "update")
        revised = self.decide(
            item, action="update", target_memory_id=old.id, target_version=1
        )
        self.assertEqual(revised.id, old.id)
        self.assertEqual(self.store.get(another.id), another)

    async def test_adjustment_without_hints_does_not_bypass_conflicts(self):
        old = self.store.record("青松计划的交付地点是江北馆。")
        for text in (
            "青松计划的交付地点并未调整至松涛馆。",
            "青松计划的交付地点并未调整至江北馆。",
            "假如青松计划的交付地点调整到松涛馆，通知我。",
            "青松计划的交付地点若调整到松涛馆，通知我。",
        ):
            with self.subTest(text=text):
                item = await self.extract(text)
                self.assertEqual(item.action, "conflict")
                self.assertEqual(item.targets, (old,))
                self.decide(item, approve=False)
        other = self.store.record("青松计划的交付地点是东海馆。")
        item = await self.extract("青松计划的交付地点调整至松涛馆。")
        self.assertEqual(item.action, "conflict")
        self.assertCountEqual(item.targets, [old, other])

    async def test_changed_version_archive_and_forget_block_pending_changes(self):
        original = self.store.record(OLD)
        self.day = 1
        change = await self.extract(NEW)
        self.store.archive(original.id, 1)
        self.assertTrue(self.pending()[0].stale)
        with self.assertRaises(ValueError):
            self.revise(change, "correct")
        self.store.archive(original.id, 1, restore=True)
        self.store.revise(original.id, 1, "银杏流水线的主分支改名为 olive-v4。")
        with self.assertRaises(ValueError):
            self.revise(change, "update")
        self.assertEqual(self.store.get(original.id).version, 2)
        self.store.forget(original.id, 2)
        self.assertFalse(self.pending())
        with self.assertRaises(ValueError):
            self.decide(change)
        self.assertEqual(
            self.db.execute(
                "SELECT status,proposal,content FROM memory_candidates"
            ).fetchone(),
            ("rejected", None, None),
        )

    async def test_no_match_visibility_and_no_permission_bypass(self):
        old = self.store.record(OLD)
        item = await self.extract(NEW, read="off")
        self.assertNotIn(old.id, repr(self.events))
        self.assertEqual(item.target_memory_id, old.id)
        for policy in (replace(REVIEW, read="off"), replace(REVIEW, write="off")):
            with self.assertRaises(ValueError):
                api.decide(
                    self.db,
                    self.workspace,
                    policy,
                    item.id,
                    approve=True,
                    action="correct",
                    target_memory_id=old.id,
                    target_version=1,
                )
        self.assertEqual(self.store.get(old.id).version, 1)
        self.decide(item, approve=False)

    async def test_review_digest_binds_target_and_rolls_back_failed_revision(self):
        original = self.store.record(OLD)
        self.day = 1
        item = await self.extract(NEW)
        with self.db:
            self.db.execute("""CREATE TRIGGER fail_review BEFORE UPDATE ON memory_candidates
                               BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.revise(item, "correct")
        self.assertEqual(self.store.get(original.id), original)
        with self.db:
            self.db.execute("DROP TRIGGER fail_review")
            self.db.execute(
                "UPDATE memory_candidates SET proposal=json_set(proposal,'$.action','add')"
            )
        with self.assertRaisesRegex(ValueError, "来源"):
            self.revise(item, "update")
        self.decide(item, approve=False)
        self.assertEqual(self.store.get(original.id), original)
