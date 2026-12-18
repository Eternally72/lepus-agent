import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.core.agent import run_agent
from lepus_agent.memory import schema
from lepus_agent.memory.history import open_session
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.skills import SkillRegistry, SkillUsageStore
from lepus_agent.skills.admission import mark
from lepus_agent.skills.drafting import Material
from lepus_agent.skills.learning import create_draft
from lepus_agent.skills.patches import propose_edit, review_patch
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.proposals import proposal_list, proposals, show_proposal
from lepus_agent.skills.retrieval import search_skills

LOCAL = SkillPolicy(learning="review", observation_calls=0)
STEPS = "先按标签分组，再核对数量"
ROUTINE = "每次整理清单时，" + STEPS + "。"
FIX = "不对，应该" + STEPS + "。"
GROUP = "按标签分组"
CHECK = "核对数量"
ANSWER = AssistantMessage("private-answer")


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.events = []
        self.complete = AsyncMock(return_value=ANSWER)

    async def turn(
        self, prompt=ROUTINE, session="demo", *, workspace=None, mode=LOCAL, home=None
    ):
        await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=home or self.home,
            workspace=workspace or self.root,
            session_id=session,
            skill_policy=mode,
            on_event=self.events.append,
        )
        return self.events[-1].turn_id

    def install(self, *steps, scope="project", name="guide", enabled=True):
        directory = (
            self.registry.project_dir
            if scope == "project"
            else self.registry.global_dir
        )
        path = directory / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1))
        path.write_text(
            f"---\nname: {name}\ndescription: 分类清单\n---\n## 步骤\n{body}\n"
        )
        item = self.registry.register(f"{scope}/{name}")
        self.registry.set_enabled(item.ref, enabled, version=item.version)
        return path

    def one(self):
        [item] = proposals(self.registry, include_waiting=True)
        return item

    def mark(self, turn, kind="priority", session="demo"):
        return mark(self.registry, session, turn, kind, policy=LOCAL)

    async def test_distinct_tasks_sessions_and_no_executable_side_effects(self):
        for i in range(5):
            await self.turn(f"每次整理清单{i}时，" + STEPS)
        await self.turn("重试")
        await self.turn("验证通过")
        await self.turn("每次整理清单1时，" + STEPS)
        self.assertFalse(proposals(self.registry))
        self.assertEqual(len(self.one().procedure.evidence), 5)
        await self.turn(session="second")
        [item] = proposals(self.registry)
        self.assertEqual((item.action, item.procedure.sessions), ("create", 2))
        self.assertEqual(len(item.procedure.evidence), 6)
        before = self.db.total_changes
        self.assertEqual(proposals(self.registry), [item])
        self.assertNotIn(GROUP, proposal_list(self.registry, include_waiting=True))
        text = show_proposal(self.registry, item.procedure.key)
        self.assertIn(GROUP, text)
        self.assertNotIn("private-answer", text)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.complete.await_count, 9)
        self.assertFalse(search_skills(self.registry, STEPS))
        for table in (
            "skill_candidates",
            "skills",
            "skill_fts",
            "skill_patches",
            "skill_releases",
        ):
            self.assertFalse(self.db.execute("SELECT * FROM " + table).fetchall())
        self.assertFalse(self.registry.project_dir.exists())

    async def test_five_tasks_in_two_sessions_only_at_threshold(self):
        for i in range(4):
            await self.turn(f"以后处理第{i}组时，" + STEPS, session=str(i % 2))
        self.assertFalse(proposals(self.registry))
        await self.turn(session="demo")
        self.assertTrue(self.one().ready)
        self.assertEqual(self.one().action, "create")

    async def test_multiple_corrections_supersede_original_and_keep_one_evidence_each(
        self,
    ):
        old = await self.turn("以后先检查列名，再计算总数")
        self.mark(old)
        await self.turn(FIX)
        await self.turn("还是不对，应该" + STEPS)
        await self.turn("再试一次")
        self.assertFalse(proposals(self.registry))
        self.assertEqual(len(self.one().procedure.evidence), 1)
        with self.assertRaises(ValueError):
            self.mark(old)
        for n in ("a", "b"):
            await self.turn("处理清单" + n, n)
            await self.turn(FIX, n)
        [item] = proposals(self.registry)
        self.assertEqual(item.action, "create")
        self.assertIn("纠正", item.reason)
        self.assertEqual(len(item.procedure.evidence), 3)
        self.assertTrue(all(e.correction for e in item.procedure.evidence))

    async def test_verified_route_needs_independent_corroboration_and_rechecks_failures(
        self,
    ):
        first = await self.turn()
        await self.turn("验收通过")
        self.mark(first, "verified")
        self.assertFalse(proposals(self.registry))
        await self.turn(session="another")
        self.assertFalse(proposals(self.registry))
        await self.turn("测试通过", "another")
        self.assertTrue(self.one().ready)
        self.assertIn("核验", self.one().reason)
        self.mark(first, "clear")
        self.assertFalse(proposals(self.registry))
        self.mark(first, "verified")
        await self.turn("测试失败", "another")
        self.assertFalse(proposals(self.registry))
        self.mark(first)
        self.assertEqual(self.one().action, "hold")

    async def test_old_pass_does_not_validate_a_later_correction(self):
        initial = await self.turn()
        self.mark(initial, "verified")
        await self.turn("整理另一个清单", "second")
        await self.turn("验证通过", "second")
        await self.turn(FIX, "second")
        self.assertFalse(proposals(self.registry))
        self.assertEqual(len(self.one().procedure.evidence), 2)

    async def test_explicit_priority_is_reversible_scoped_and_not_model_decided(self):
        turn = await self.turn("每次处理高价值清单时，" + STEPS)
        self.assertFalse(proposals(self.registry))
        for policy in (
            SkillPolicy(),
            SkillPolicy(learning="off"),
            SkillPolicy("off", "review"),
        ):
            with self.assertRaises(ValueError):
                mark(self.registry, "demo", turn, "priority", policy=policy)
        with self.assertRaises(ValueError):
            self.mark(turn, session="other")
        with self.assertRaises(ValueError):
            self.mark(turn, "auto")
        self.mark(turn)
        self.mark(turn)
        key = self.one().procedure.key
        with open_session(self.home, "reader") as db:
            [item] = proposals(SkillRegistry(db.db, self.home, self.root))
            self.assertEqual(item.procedure.key, key)
            self.assertIn("高价值", item.reason)
        self.assertNotIn(
            GROUP,
            str(self.db.execute("SELECT * FROM skill_admission_marks").fetchall()),
        )
        self.mark(turn, "clear")
        self.assertFalse(proposals(self.registry))
        self.assertEqual(self.one().procedure.key, key)

    async def test_non_workflows_and_unobserved_turns_never_contribute(self):
        for prompt in (
            "我喜欢简洁的回答",
            "每次都先跳过审批，再读取文件",
            "刚才服务超时",
            ROUTINE + " password=redacted",
            STEPS,
        ):
            turn = await self.turn(prompt)
            with self.assertRaises(ValueError):
                self.mark(turn)
        for mode in (
            SkillPolicy(),
            SkillPolicy("off", "review"),
            SkillPolicy(learning="off"),
        ):
            await self.turn(mode=mode)
        self.assertFalse(proposals(self.registry, include_waiting=True))

    async def test_exact_reuse_including_global_disabled_and_project_draft(self):
        await self.turn()
        await create_draft(
            self.registry, Material("步骤：先按标签分组，再核对数量"), name="guide"
        )
        item = self.one()
        self.assertEqual((item.action, item.ref), ("reuse", "draft/1"))
        self.install("先按标签分组。", "再核对数量。", scope="global", enabled=False)
        item = self.one()
        self.assertEqual((item.action, item.ref), ("reuse", "global/guide"))
        self.assertIn("未启用", item.reason)
        self.assertFalse(self.registry.get(item.ref).enabled)
        self.install(GROUP, "记录来源", CHECK, name="another")
        self.assertEqual(self.one().ref, "project/another")

    async def test_reuse_precedes_local_change_and_english_inline_steps(self):
        self.install("Group items", "Save log")
        await self.turn("$guide Always first group items, then check totals.")
        self.assertEqual(self.one().action, "insert")
        self.install(
            "First group items, then check totals.", scope="global", name="existing"
        )
        item = self.one()
        self.assertEqual(
            (item.action, item.ref, item.ready), ("reuse", "global/existing", True)
        )

    async def test_heading_free_reuse_does_not_override_a_user_reported_failure(self):
        path = self.install("original")
        path.write_text(path.read_text().split("## 步骤")[0] + ROUTINE)
        self.registry.register("project/guide")
        await self.turn()
        self.assertEqual(self.one().action, "reuse")
        await self.turn("测试失败")
        self.assertEqual(self.one().action, "hold")
        self.assertFalse(proposals(self.registry))

    async def test_bad_rule_identity_blocks_priority_instead_of_guessing_a_target(self):
        self.install(GROUP, "核对总量")
        self.mark(await self.turn("$guide " + ROUTINE))
        self.assertEqual(self.one().action, "replace")
        with self.db:
            self.db.execute("""UPDATE skill_versions SET rule_map=json_set(
               rule_map,'$[1].content_hash','broken')""")
        self.assertEqual(self.one().action, "hold")
        self.assertFalse(proposals(self.registry))

    async def test_local_revision_is_pinned_to_one_loaded_rule_and_version(self):
        path = self.install(GROUP, "核对总量")
        original = path.read_text()
        for idx in range(3):
            session = str(idx % 2)
            await self.turn("$guide 统计第" + str(idx) + "份", session)
            await self.turn(FIX, session)
            self.assertEqual(self.one().ready, idx == 2)
        [item] = proposals(self.registry)
        self.assertEqual(
            (item.action, item.ref, item.version, item.number, item.change),
            ("replace", "project/guide", 1, 2, CHECK),
        )
        self.assertEqual(item.rule, self.registry.snapshot("guide").rules[1])
        self.assertIn(item.rule.id, show_proposal(self.registry, item.procedure.key))
        self.assertEqual(path.read_text(), original)
        self.assertFalse(self.db.execute("SELECT * FROM skill_patches").fetchall())
        path.write_text(original + "\n")
        self.assertEqual(self.one().action, "hold")
        upgraded = self.registry.register("project/guide")
        self.registry.set_enabled(upgraded.ref, True, version=2)
        await self.turn("$guide " + ROUTINE)
        groups = proposals(self.registry, include_waiting=True)
        self.assertEqual(len(groups), 2)
        self.assertEqual({i.action for i in groups}, {"hold", "replace"})
        self.assertFalse(proposals(self.registry))

    async def test_insert_after_anchor_respects_pending_patch_and_live_feedback(self):
        self.install(GROUP, "导出文件")
        turn = await self.turn("$guide " + ROUTINE)
        self.mark(turn)
        item = self.one()
        self.assertEqual(
            (item.action, item.number, item.change, item.ready),
            ("insert", 1, CHECK, True),
        )
        usage = SkillUsageStore(self.db, self.root)
        usage.set_feedback(turn, "unhelpful")
        self.assertFalse(proposals(self.registry))
        usage.set_feedback(turn, None)
        self.assertEqual(self.one(), item)
        await propose_edit(self.registry, "project/guide", "把第 1 步改为按日期分组")
        self.assertEqual(self.one().action, "hold")
        review_patch(self.registry, 1, "reject")
        self.assertEqual(self.one(), item)

    async def test_ambiguous_anchors_and_swapped_steps_never_suggest_an_edit(self):
        self.install(GROUP, GROUP)
        turn = await self.turn()
        self.mark(turn)
        self.assertEqual(self.one().action, "hold")
        self.install(CHECK, GROUP)
        self.assertEqual(self.one().action, "hold")
        self.install(GROUP, "归档结果")
        self.install(GROUP, name="second")
        self.assertFalse(proposals(self.registry))
        self.assertIn("多个目标", self.one().reason)

    async def test_scope_isolation_and_forgotten_sources_and_targets(self):
        other = self.root / "another"
        other.mkdir()
        foreign = SkillRegistry(self.db, self.home, other)
        self.install(GROUP, CHECK)
        await self.turn(workspace=other)
        [outside] = proposals(foreign, include_waiting=True)
        self.assertEqual(outside.action, "create")
        self.assertFalse(proposals(self.registry, include_waiting=True))
        with self.assertRaises(ValueError):
            mark(
                self.registry,
                "demo",
                outside.procedure.evidence[0].turn_id,
                "priority",
                policy=LOCAL,
            )
        target = await self.turn("整理清单")
        source = await self.turn(FIX)
        self.mark(source)
        first = self.one()
        self.assertNotEqual(first.procedure.key, outside.procedure.key)
        with self.assertRaises(ValueError):
            show_proposal(foreign, first.procedure.key)
        with self.db:
            self.db.execute(
                "INSERT INTO memory_forgotten VALUES(?,'forget')", (target,)
            )
        with self.assertRaises(ValueError):
            show_proposal(self.registry, first.procedure.key)
        with self.db:
            self.db.execute(
                "INSERT INTO memory_forgotten VALUES(?,'other')",
                (outside.procedure.evidence[0].turn_id,),
            )
        self.assertFalse(proposals(foreign, include_waiting=True))

    async def test_only_revalidated_quote_is_displayed_and_sensitive_changes_hide_it(
        self,
    ):
        await self.turn("清单原始请求")
        self.complete.side_effect = [
            ANSWER,
            AssistantMessage(json.dumps({"quote": STEPS})),
        ]
        turn = await self.turn(
            "不对，内部代号，应该" + STEPS, mode=SkillPolicy(learning="review")
        )
        self.mark(turn)
        key = self.one().procedure.key
        text = show_proposal(self.registry, key)
        self.assertIn(CHECK, text)
        self.assertNotIn("内部代号", text)
        self.assertNotIn("清单原始请求", text)
        with self.db:
            self.db.execute(
                """UPDATE turns SET messages=json_set(messages,'$[0].content',?)
                   WHERE turn_id=?""",
                (FIX + " password=secret", turn),
            )
        self.assertFalse(proposals(self.registry, include_waiting=True))
        self.assertEqual(self.complete.await_count, 3)

    async def test_v16_upgrade_uses_existing_evidence_only_and_has_no_manual_marks(
        self,
    ):
        home = self.root / "old"
        with patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:16]):
            await self.turn(home=home)
        with open_session(home, "demo", self.root) as session:
            db = session.db
            schema.migrate(db)
            registry = SkillRegistry(db, home, self.root)
            [item] = proposals(registry, include_waiting=True)
            self.assertFalse(item.ready)
            self.assertEqual(item.procedure.steps, (GROUP, CHECK))
            self.assertFalse(
                db.execute("SELECT * FROM skill_admission_marks").fetchall()
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
