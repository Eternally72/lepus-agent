"""S34 reviews belong to exact evidence. Erasure follows the published lineage."""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api
from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_local_memory, open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.sessions.history import read_history
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.admission import mark
from lepus_agent.skills.drafting import Material, local_draft
from lepus_agent.skills.engine import ActiveSkill, SkillRevoked
from lepus_agent.skills.learning import create_draft, draft_list, from_turns, show_draft
from lepus_agent.skills.patches import propose_edit, review_patch, show_patch
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.proposals import proposal_list, proposals
from lepus_agent.skills.releases import preview_release, publish_release, release_list
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.skills.reviews import decide, pending, review_list
from lepus_agent.storage.database import open_database
from lepus_agent.tools import ToolCall
from tests.legacy import schema_at

LOCAL = SkillPolicy(learning="review", observation_calls=0)
OFF = SkillPolicy(learning="off")
FLOW = "每次整理清单时，先按标签分组，再核对数量。"
PRIVATE = "蓝杉项目专用处理规则"
REF = "project/guide"
EDIT = "把第 1 步改为核对蓝杉项目专用处理规则。"


class SkillReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.file = self.registry.project_dir / "guide" / "SKILL.md"
        self.complete = AsyncMock(return_value=AssistantMessage(PRIVATE))

    async def turn(self, session="demo", prompt=FLOW, *, home=None, workspace=None):
        events = []
        await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=home or self.home,
            workspace=workspace or self.root,
            session_id=session,
            skill_policy=LOCAL,
            on_event=events.append,
        )
        return events[-1].turn_id

    def mark(self, turn, kind="priority", session="demo"):
        mark(self.registry, session, turn, kind, policy=LOCAL)

    def one(self):
        [entry] = pending(self.registry)
        return entry

    def publish(self, ref="draft/1", registry=None):
        registry = registry or self.registry
        preview = preview_release(registry, ref)
        publish_release(registry, ref, preview.confirmation)

    async def draft(self):
        turn = await self.turn()
        store = AtomicStore(self.db, self.root, turn)
        memory = store.record(PRIVATE)
        await create_draft(
            self.registry, from_turns(self.registry, "demo", "1"), name="guide"
        )
        return store, memory

    async def test_rejection_requires_a_new_independent_task_not_a_changed_mark(self):
        initial = await self.turn()
        self.mark(initial)
        first = self.one()
        self.assertIn("1 个任务", first.details)
        self.assertIn("已拒绝", decide(self.registry, first.code, "reject", policy=OFF))
        self.assertFalse(proposals(self.registry))
        self.assertIn("已拒绝", proposal_list(self.registry, include_waiting=True))
        self.mark(initial, "clear")
        self.mark(initial)
        self.assertFalse(pending(self.registry))
        await self.turn()
        await self.turn(prompt="验证通过")
        self.assertFalse(pending(self.registry))
        with open_session(self.home, "reload") as session:
            self.assertFalse(pending(SkillRegistry(session.db, self.home, self.root)))
        other = await self.turn("second")
        second = self.one()
        self.assertNotEqual(first.code, second.code)
        self.assertIn("2 个任务", second.details)
        decide(self.registry, second.code, "reject", policy=LOCAL)
        store = AtomicStore(self.db, self.root, other)
        store.forget(store.record("补充依据").id, 1)
        self.assertFalse(pending(self.registry))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_reviews").fetchone(), (2,)
        )

    async def test_acceptance_binds_to_evidence_is_scoped_and_never_publishes(self):
        turn = await self.turn()
        self.mark(turn)
        first = self.one()
        for mode in (OFF, SkillPolicy(), SkillPolicy("off", "review")):
            with self.assertRaises(ValueError):
                decide(self.registry, first.code, "accept", policy=mode)
        other = self.root / "other"
        foreign = SkillRegistry(self.db, self.home, other)
        outside = await self.turn(workspace=other)
        mark(foreign, "demo", outside, "priority", policy=LOCAL)
        with self.assertRaises(ValueError):
            decide(foreign, first.code, "accept", policy=LOCAL)
        await self.turn("another")
        with self.assertRaises(ValueError):
            decide(self.registry, first.code, "accept", policy=LOCAL)
        code = self.one().code
        self.assertIn("已采纳", decide(self.registry, code, "accept", policy=LOCAL))
        with self.assertRaises(ValueError):
            decide(self.registry, code, "reject", policy=LOCAL)
        self.assertFalse(pending(self.registry))
        self.assertTrue(pending(foreign))
        self.assertIn("已采纳", proposal_list(self.registry, include_waiting=True))
        self.assertNotIn(PRIVATE, review_list(foreign))
        row = str(self.db.execute("SELECT * FROM skill_reviews").fetchall())
        for hidden in ("按标签", PRIVATE, turn, "demo"):
            self.assertNotIn(hidden, row)
        for table in ("skills", "skill_candidates", "skill_patches", "skill_fts"):
            self.assertFalse(self.db.execute(f"SELECT 1 FROM {table}").fetchone())
        self.assertEqual(self.complete.await_count, 3)

    async def test_changed_file_or_version_invalidates_review_and_reuse_is_not_pending(
        self,
    ):
        self.mark(await self.turn())
        before = self.one()
        self.file.parent.mkdir(parents=True)
        text = "---\nname: guide\ndescription: 清单\n---\n## 步骤\n1. 按标签分组\n"
        self.file.write_text(text)
        self.registry.register(REF)
        self.registry.set_enabled(REF, True, version=1)
        after = self.one()
        self.assertIn("新增规则", after.details)
        with self.assertRaises(ValueError):
            decide(self.registry, before.code, "accept", policy=LOCAL)
        self.file.write_text(text + "2. 核对数量\n")
        with self.assertRaises(ValueError):
            decide(self.registry, after.code, "reject", policy=LOCAL)
        self.registry.scan()
        self.assertIn("复用", proposal_list(self.registry, include_waiting=False))
        self.assertFalse(pending(self.registry))

    async def test_review_filters_unrelated_snapshots_in_bulk_and_rechecks_writer_race(
        self,
    ):
        self.mark(await self.turn())
        before = self.one()
        for i in range(25):
            path = self.registry.project_dir / f"notes-{i}" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(
                f"---\nname: notes-{i}\ndescription: 文档\n---\n## 步骤\n1. 阅读说明\n"
            )
        self.registry.scan()
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            self.assertEqual(self.one(), before)
        finally:
            self.db.set_trace_callback(None)
        self.assertLess(len(statements), 15)

        # A different terminal introduces a complete match just before the
        # review transaction. The stale create suggestion may not be accepted.
        with open_session(self.home, "other") as other:
            registry = SkillRegistry(other.db, self.home, self.root)
            self.file.parent.mkdir(parents=True)
            self.file.write_text(
                "---\nname: guide\ndescription: 清单\n---\n## 步骤\n1. 按标签分组\n2. 核对数量\n"
            )
            changed = []

            def update(statement):
                if statement == "BEGIN IMMEDIATE" and not changed:
                    changed.append(registry.register(REF))

            self.db.set_trace_callback(update)
            try:
                with self.assertRaisesRegex(ValueError, "变化"):
                    decide(self.registry, before.code, "accept", policy=LOCAL)
            finally:
                self.db.set_trace_callback(None)
        self.assertTrue(changed)
        self.assertFalse(pending(self.registry))

    async def test_correcting_the_target_withdraws_a_correction_and_accepted_advice(
        self,
    ):
        anchor = await self.turn(prompt="帮我整理")
        turn = await self.turn(prompt="不对，应该先按标签分组，再核对数量。")
        self.mark(turn)
        store = AtomicStore(self.db, self.root, anchor)
        item = store.record("原始依据")
        decide(self.registry, self.one().code, "accept", policy=LOCAL)
        store.revise(item.id, 1, "更正依据", correction=True)
        self.assertFalse(proposals(self.registry, include_waiting=True))
        with self.assertRaises(ValueError):
            self.mark(turn)
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 4)

    async def test_original_task_withdrawal_reaches_the_published_correction(self):
        anchor = await self.turn(prompt="帮我整理")
        correction = await self.turn(prompt="不对，应该先按标签分组，再核对数量。")
        self.mark(correction)
        store = AtomicStore(self.db, self.root, anchor)
        item = store.record("原始依据")
        [proposal] = proposals(self.registry)
        decide(self.registry, self.one().code, "accept", policy=LOCAL)
        candidate = api.generate_skill_candidate(
            self.registry, proposal.procedure.key, policy=LOCAL
        )
        policy = api.SkillReleasePolicy(LOCAL)
        decision = api.judge_skill_release(self.registry, candidate.id, policy=policy)
        request = f"decision/{decision.id}"
        preview = preview_release(self.registry, request, policy=policy)
        publish_release(self.registry, request, preview.confirmation, policy=policy)
        self.registry.set_enabled(preview.target, True, version=1)
        self.assertTrue(self.registry.list())
        store.revise(item.id, 1, "更正依据", correction=True)
        self.assertFalse(self.registry.list())
        self.assertFalse(search_skills(self.registry, "按标签分组"))
        with self.assertRaises(ValueError):
            self.registry.resolve(preview.target)

    async def test_accepting_two_evidence_groups_for_one_rule_does_not_reopen_either(
        self,
    ):
        self.file.parent.mkdir(parents=True)
        self.file.write_text(
            "---\nname: guide\ndescription: 清单\n---\n## 步骤\n1. 按标签分组\n"
        )
        self.registry.register(REF)
        self.registry.set_enabled(REF, True, version=1)
        self.mark(await self.turn())
        self.mark(await self.turn("other", "$guide " + FLOW), session="other")
        first, second = pending(self.registry)
        decide(self.registry, first.code, "accept", policy=LOCAL)
        self.assertEqual(self.one(), second)
        decide(self.registry, second.code, "accept", policy=LOCAL)
        self.assertFalse(pending(self.registry))

    async def test_corrected_multi_turn_draft_cannot_publish_or_block_other_proposals(
        self,
    ):
        turn = await self.turn()
        second = await self.turn(prompt="检查结果")
        self.mark(turn)
        await create_draft(
            self.registry, from_turns(self.registry, "demo", "1,2"), name="guide"
        )
        await propose_edit(self.registry, "draft/1", EDIT)
        review_patch(self.registry, 1, "approve")
        preview = preview_release(self.registry, "patch/1")
        store = AtomicStore(self.db, self.root, second)
        item = store.record(PRIVATE)
        store.revise(item.id, 1, "更正", correction=True)
        self.assertIn("暂无", draft_list(self.registry))
        for action in (
            lambda: from_turns(self.registry, "demo", "last"),
            lambda: show_draft(self.registry, 1),
            lambda: show_patch(self.registry, 1),
            lambda: publish_release(self.registry, "patch/1", preview.confirmation),
        ):
            with self.assertRaisesRegex(ValueError, "失效|纠正"):
                action()
        self.assertFalse(self.file.exists())
        self.assertIn("新建项目技能", self.one().details)
        store.forget(item.id, 2)
        self.assertNotIn(
            PRIVATE, str(self.db.execute("SELECT * FROM skill_candidates").fetchall())
        )

    async def test_forgetting_during_generation_does_not_save_or_resend(self):
        turn = await self.turn()
        material = from_turns(self.registry, "demo", "last")
        store = AtomicStore(self.db, self.root, turn)
        item = store.record(PRIVATE)

        async def generate(material, name):
            store.forget(item.id, 1)
            return local_draft(material, name)

        gen = AsyncMock(side_effect=generate)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "遗忘"):
                await create_draft(self.registry, material, generate=gen)
        gen.assert_awaited_once()
        self.assertIn("暂无", draft_list(self.registry))

    async def test_forget_erases_draft_patch_descendants_rollbacks_and_fts(self):
        store, memory = await self.draft()
        await propose_edit(self.registry, "draft/1", EDIT)
        review_patch(self.registry, 1, "approve")
        self.publish("patch/1")
        await propose_edit(
            self.registry, REF, "把第 1 步改为再次核对蓝杉项目专用处理规则。"
        )
        review_patch(self.registry, 2, "approve")
        self.publish("patch/2")
        self.registry.rollback(REF, 1, version=2)
        self.registry.set_local_aliases(REF, [PRIVATE], version=3)
        self.registry.set_enabled(REF, True, version=3)
        original = self.file.read_text()
        active = ActiveSkill(REF, self.registry.resolve(REF), self.registry)
        self.assertTrue(search_skills(self.registry, "guide"))
        await create_draft(self.registry, Material("步骤：检查表格"), name="table")
        self.publish("draft/2")
        store.forget(memory.id, 1)
        self.assertFalse(self.registry.get(REF).enabled)
        with self.assertRaises(SkillRevoked):
            active.check_active()
        self.assertNotIn(PRIVATE, self.file.read_text())
        self.assertFalse(search_skills(self.registry, "guide"))
        self.assertTrue(self.registry.snapshot("project/table"))
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 2)
        for table in (
            "skill_candidates",
            "skills",
            "skill_versions",
            "skill_patches",
            "skill_fts",
        ):
            self.assertNotIn(
                PRIVATE, str(self.db.execute(f"SELECT * FROM {table}").fetchall())
            )
        for action in (
            lambda: self.registry.resolve(REF),
            lambda: self.registry.snapshot(REF, version=1),
            lambda: self.registry.rollback(REF, 2, version=3),
            lambda: self.registry.set_enabled(REF, True, version=3),
        ):
            with self.assertRaises(ValueError):
                action()
        self.file.write_text(original)
        self.assertTrue(self.registry.scan())
        with self.assertRaisesRegex(ValueError, "遗忘"):
            self.registry.register(REF, origin="learned")
        self.registry.rebuild_index()
        self.assertFalse(self.registry.list())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_correction_suspends_without_erasing_then_forget_preserves_user_changes(
        self,
    ):
        store, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        store.revise(memory.id, 1, "纠正后的资料", correction=True)
        self.assertFalse(self.registry.get(REF).enabled)
        self.assertIn(PRIVATE, self.file.read_text())
        self.file.write_text("手动写入，保留")
        with self.assertLogs("lepus_agent.skills.publication", level="WARNING"):
            store.forget(memory.id, 2)
        self.assertEqual(self.file.read_text(), "手动写入，保留")
        self.assertTrue(self.registry.scan())
        self.assertFalse(self.registry.list())
        self.assertFalse(
            self.db.execute("SELECT 1 FROM skill_versions WHERE source!=''").fetchone()
        )

    async def test_failed_forget_rolls_back_and_interrupted_file_cleanup_retries(self):
        store, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        self.db.execute("""CREATE TRIGGER fail BEFORE DELETE ON memories
                            BEGIN SELECT RAISE(ABORT,'aborted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            store.forget(memory.id, 1)
        self.assertTrue(self.registry.resolve(REF))
        self.db.execute("DROP TRIGGER fail")
        with patch("lepus_agent.skills.publication.clean_forgotten"):
            store.forget(memory.id, 1)
        self.assertIn(PRIVATE, self.file.read_text())
        self.assertFalse(self.registry.list())
        with open_session(self.home, "resume"):
            self.assertNotIn(PRIVATE, self.file.read_text())
            self.assertFalse(
                self.db.execute(
                    "SELECT 1 FROM skill_withdrawals WHERE file_pending"
                ).fetchone()
            )

    async def test_cleanup_read_failure_does_not_fail_a_committed_forget(self):
        store, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)

        def fail_pending_read(action, table, column, database, source):
            if (
                action == sqlite3.SQLITE_READ
                and table == "skill_withdrawals"
                and column == "file_pending"
                and not self.db.in_transaction
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(fail_pending_read)
        try:
            with self.assertLogs(level="WARNING") as logs:
                store.forget(memory.id, 1)
        finally:
            self.db.set_authorizer(None)
        self.assertNotIn(PRIVATE, str(logs.output))
        self.assertFalse(self.registry.list())
        self.assertIn(PRIVATE, self.file.read_text())
        self.assertIsNone(self.db.execute("SELECT id FROM memories").fetchone())
        with open_local_memory(self.home):
            self.assertNotIn(PRIVATE, self.file.read_text())

    async def test_correction_of_newer_version_preserves_valid_older_source(self):
        _, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        later = AtomicStore(self.db, self.root, "later")
        later.revise(memory.id, 1, "下一阶段的验收规则")
        later.revise(memory.id, 2, "纠正下一阶段的规则", correction=True)
        self.assertTrue(self.registry.resolve(REF))
        self.assertIn(PRIVATE, self.file.read_text())
        later.forget(memory.id, 3)
        self.assertFalse(self.registry.list())
        self.assertNotIn(PRIVATE, self.file.read_text())

    async def test_rollback_of_correction_restores_both_skills_and_evidence(self):
        store, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        with self.assertRaisesRegex(RuntimeError, "abort"), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            store.revise(memory.id, 1, "纠正", correction=True)
            self.assertFalse(self.registry.list())
            with self.assertRaisesRegex(ValueError, "纠正"):
                from_turns(self.registry, "demo", "1")
            raise RuntimeError("abort")
        self.assertEqual(store.get(memory.id), memory)
        self.assertTrue(self.registry.resolve(REF))
        self.assertTrue(from_turns(self.registry, "demo", "1"))
        self.assertIn(PRIVATE, self.file.read_text())

    async def test_bare_connection_withdraws_immediately_and_runtime_finishes_files(
        self,
    ):
        _, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        with open_database(self.home) as db:
            AtomicStore(db, self.root, "offline").forget(memory.id, 1)
        self.assertFalse(self.registry.list())
        self.assertEqual(
            self.db.execute("SELECT file_pending FROM skill_withdrawals").fetchall(),
            [(1,)],
        )
        self.assertIn(PRIVATE, self.file.read_text())
        with open_session(self.home, "retry"):
            self.assertNotIn(PRIVATE, self.file.read_text())

    async def test_management_without_a_conversation_retries_pending_erasure(self):
        store, memory = await self.draft()
        self.publish()
        with patch("lepus_agent.skills.publication.clean_forgotten"):
            store.forget(memory.id, 1)
        self.assertIn(PRIVATE, self.file.read_text())
        with migrations.open_state(self.home):
            self.assertIn(PRIVATE, self.file.read_text())
        with open_local_memory(self.home):
            self.assertNotIn(PRIVATE, self.file.read_text())
            self.assertFalse(
                self.db.execute(
                    "SELECT 1 FROM skill_withdrawals WHERE file_pending"
                ).fetchone()
            )

    async def seed_summary(self, content=PRIVATE):
        scope = {"home": self.home, "workspace": self.root}
        policy = api.MemoryPolicy(write="auto")
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    AssistantMessage("收到"),
                    AssistantMessage(
                        json.dumps({"title": "蓝杉项目", "summary": content})
                    ),
                ]
            )
        )
        await api.run_agent(
            "约定为" + content,
            provider,
            session_id=content,
            memory_policy=policy,
            **scope,
        )
        await api.consolidate_memory(provider, policy=policy, **scope)
        return next(
            d
            for d in (await api.session_memory(**scope)).summaries
            if d.summary == content
        )

    def withdraw(self, item):
        api.forget_summary(item.id, home=self.home, workspace=self.root)

    async def test_search_citation_follows_the_exact_version_into_a_later_draft(self):
        memory = await self.seed_summary()
        call = ToolCall("read", "memory_search", '{"query":"#' + str(memory.id) + '"}')
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(call,)),
            AssistantMessage("处理方法为" + PRIVATE),
        ]
        turn = await self.turn()
        self.mark(turn)
        self.assertIn("低频高价值", self.one().details)
        await create_draft(
            self.registry, from_turns(self.registry, "demo", "1"), name="guide"
        )
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        self.assertEqual(
            self.db.execute(
                "SELECT turn_id,digest_id FROM learning_summary_quotes"
            ).fetchall(),
            [(turn, memory.id)],
        )
        self.withdraw(memory)
        self.assertFalse(pending(self.registry))
        self.assertFalse(self.registry.list())
        self.assertNotIn(PRIVATE, self.file.read_text())
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "demo", "last")

    async def test_repeated_quotes_inherit_sources_without_tainting_other_turns(self):
        item = await self.seed_summary()
        lookup = ToolCall("read", "memory_search", '{"query":"#' + str(item.id) + '"}')
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(lookup,)),
            AssistantMessage(PRIVATE),
            AssistantMessage("要求为" + PRIVATE),
            AssistantMessage(PRIVATE),
            AssistantMessage("先检查目录，再整理清单"),
        ]
        for prompt in ("查验收要求", "再说一遍", "只保留原话", "整理目录"):
            await self.turn(prompt=prompt)
        await create_draft(
            self.registry, from_turns(self.registry, "demo", "3"), name="guide"
        )
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        self.withdraw(item)
        self.assertFalse(self.registry.get(REF).enabled)
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "demo", "2")
        self.assertNotIn(PRIVATE, self.file.read_text())
        self.assertIn("整理目录", from_turns(self.registry, "demo", "4").text)
        self.complete.side_effect = None
        await self.turn(prompt="原样重复第 3 轮")
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "demo", "last")

    async def test_unreplayed_answer_does_not_link_equal_text_from_another_session(
        self,
    ):
        item = await self.seed_summary()
        lookup = ToolCall("read", "memory_search", '{"query":"#' + str(item.id) + '"}')
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(lookup,)),
            AssistantMessage(PRIVATE),
            AssistantMessage(PRIVATE),
        ]
        await self.turn(prompt="查验收要求")
        await self.turn(session="other", prompt="重复")
        self.withdraw(item)
        self.assertIn(PRIVATE, from_turns(self.registry, "other", "1").text)

    async def test_forgetting_follows_a_second_draft_from_a_loaded_skill(self):
        store, memory = await self.draft()
        self.publish()
        self.registry.set_enabled(REF, True, version=1)
        await self.turn("child", "$guide 生成另一种报告")
        material = from_turns(self.registry, "child", "last")
        await create_draft(self.registry, material, name="report")
        self.publish("draft/2")
        self.registry.set_enabled("project/report", True, version=1)
        self.assertEqual(len(self.registry.list()), 2)
        store.forget(memory.id, 1)
        self.assertFalse(self.registry.list())
        self.assertEqual(release_list(self.registry).count("已暂停"), 2)
        self.assertNotIn(
            PRIVATE, (self.registry.project_dir / "report/SKILL.md").read_text()
        )
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "child", "last")

    async def test_recalled_but_unused_memory_does_not_invalidate_an_independent_draft(
        self,
    ):
        used = await self.seed_summary()
        unrelated = await self.seed_summary("蓝杉项目的常规会议设在周二")
        await self.turn(prompt="蓝杉项目")
        sent = self.complete.await_args.args[0][0].content
        self.assertIn(PRIVATE, sent)
        self.assertIn("常规会议", sent)
        await create_draft(
            self.registry, from_turns(self.registry, "demo", "1"), name="guide"
        )
        self.withdraw(unrelated)
        self.assertIn(PRIVATE, show_draft(self.registry, 1))
        self.withdraw(used)
        self.assertIn("暂无", draft_list(self.registry))

    async def test_concurrent_forget_during_model_call_prevents_later_learning(self):
        used = await self.seed_summary()

        async def answer(messages, *, tools):
            self.assertIn(PRIVATE, messages[0].content)
            self.withdraw(used)
            return AssistantMessage(PRIVATE)

        self.complete.side_effect = answer
        await self.turn(prompt="蓝杉项目")
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 2)
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "demo", "1")

    async def test_forget_during_replay_blocks_learning_even_for_a_shorter_reply(self):
        item = await self.seed_summary()
        lookup = ToolCall("read", "memory_search", '{"query":"#' + str(item.id) + '"}')
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(lookup,)),
            AssistantMessage("整理清单时，请使用" + PRIVATE),
        ]
        await self.turn(prompt="查验收要求")

        async def repeat(messages, *, tools):
            self.assertIn(PRIVATE, messages[-2].content)
            self.assertNotIn(PRIVATE, messages[0].content)
            self.withdraw(item)
            return AssistantMessage(PRIVATE)

        self.complete.side_effect = repeat
        turn = await self.turn(prompt="只保留原话")
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "demo", "2")
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM skill_observed_turns WHERE turn_id=?", (turn,)
            ).fetchone()
        )

    async def test_erasure_during_replay_blocks_copy_of_the_previous_final_answer(self):
        answer = "验收时需要按该项目的专属规范操作"
        self.complete.return_value = AssistantMessage(answer)
        first = await self.turn(prompt="记住" + PRIVATE)
        store = AtomicStore(self.db, self.root, first)
        item = store.record(PRIVATE)

        async def repeat(messages, *, tools):
            self.assertEqual(messages[-2].content, answer)
            store.forget(item.id, 1)
            return AssistantMessage(answer)

        self.complete.side_effect = repeat
        await self.turn(prompt="准确复述上个回答")
        with self.assertRaisesRegex(ValueError, "遗忘"):
            from_turns(self.registry, "demo", "2")

    async def test_upgrade_scrubs_already_forgotten_v17_draft_and_version(self):
        home = self.root / "legacy"
        with schema_at(17):
            turn = await self.turn(home=home)
            with open_session(home, "old") as old:
                registry = SkillRegistry(old.db, home, self.root)
                await create_draft(
                    registry, from_turns(registry, "demo", "1"), name="guide"
                )
                self.publish(registry=registry)
                store = AtomicStore(old.db, self.root, turn)
                store.forget(store.record(PRIVATE).id, 1)
                self.assertIn(PRIVATE, registry.snapshot(REF).document.source)
        with open_session(home, "after") as session:
            self.assertEqual(
                session.db.execute("PRAGMA user_version").fetchone(),
                (len(migrations.MIGRATIONS),),
            )
            self.assertNotIn(
                PRIVATE, (registry.project_dir / "guide/SKILL.md").read_text()
            )
            self.assertFalse(
                session.db.execute("SELECT * FROM skill_reviews").fetchall()
            )
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
