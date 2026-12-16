"""A reviewed proposal can commit one disabled version, without re-generation."""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.memory import schema
from lepus_agent.memory.history import open_session
from lepus_agent.provider.base import AssistantMessage, ProviderTimeout
from lepus_agent.skills import InstallRequest, SkillRegistry, install_skill
from lepus_agent.skills.drafting import Material, model_draft
from lepus_agent.skills.learning import (
    create_draft,
    discard_draft,
    draft_list,
    show_draft,
)
from lepus_agent.skills.patches import (
    patch_list,
    propose_edit,
    review_patch,
    show_patch,
)
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.releases import preview_release, publish_release, release_list
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.skills.updates import apply_update, stage_update

SOURCE = """---
name: guide
description: 清单校验
metadata: {owner: system, enabled: true}
---
## 步骤
1. 阅读清单。
2. 检查数字。
3. 列出差异。
## 验收
- 每组都有记录。
"""
REF = "project/guide"
EDIT = "将第 2 步改为核对分组总和。"
CHANGED = SOURCE.replace("检查数字。", "核对分组总和。")


class SkillReleaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "test", self.root)).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.file = self.registry.project_dir / "guide" / "SKILL.md"

    def register(self, source=SOURCE):
        self.file.parent.mkdir(parents=True)
        self.file.write_text(source)
        self.registry.register(REF)
        return self.registry.set_enabled(REF, True, version=1)

    async def draft(self):
        await create_draft(self.registry, Material(SOURCE))

    async def approve(self, ref=REF, instruction=EDIT):
        await propose_edit(self.registry, ref, instruction)
        review_patch(self.registry, 1, "approve")
        return preview_release(self.registry, "patch/1")

    def publish(self, plan):
        return publish_release(self.registry, plan.request, plan.confirmation)

    def no_release(self):
        for table in ("skill_releases", "skill_publications"):
            self.assertEqual(self.db.execute(f"SELECT * FROM {table}").fetchall(), [])
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_draft_publication_is_explicit_scoped_and_idempotent(self):
        await self.draft()
        plan = preview_release(self.registry, "draft/1")
        self.assertIn(SOURCE, plan.details)
        self.assertIn("--confirm", plan.describe())
        self.assertFalse(self.file.exists())
        self.assertFalse(self.registry.list(include_disabled=True))
        with self.assertRaises(ValueError):
            publish_release(self.registry, "draft/1", "0" * 20)
        self.no_release()
        self.assertIn("未启用", self.publish(plan))
        item = self.registry.get(REF)
        self.assertEqual(
            (item.origin, item.owner, item.enabled, item.version),
            ("learned", "user", False, 1),
        )
        self.assertEqual(self.file.read_text(), SOURCE)
        self.assertFalse(search_skills(self.registry, "guide"))
        self.assertIn("暂无", draft_list(self.registry))
        self.assertIn("已发布", show_draft(self.registry, 1))
        with self.assertRaises(ValueError):
            discard_draft(self.registry, 1)
        with self.assertRaises(ValueError):
            await propose_edit(self.registry, "draft/1", EDIT)
        self.registry.set_enabled(REF, True, version=1)
        self.assertEqual(self.registry.resolve(REF).document.source, SOURCE)
        self.assertIn("未重复", self.publish(plan))
        self.assertEqual(self.registry.get(REF).version, 1)
        self.assertTrue(self.registry.get(REF).enabled)
        self.assertIn("draft/1 → project/guide v1", release_list(self.registry))
        self.assertIn("复用", await create_draft(self.registry, Material(SOURCE)))
        self.assertFalse(self.db.execute("SELECT * FROM skill_sources").fetchall())

    async def test_approved_draft_patch_has_a_single_publication_and_archived_diff(
        self,
    ):
        await self.draft()
        initial = preview_release(self.registry, "draft/1")
        plan = await self.approve("draft/1")
        with self.assertRaises(ValueError):
            self.publish(initial)
        await propose_edit(self.registry, "draft/1", "删除第 1 步")
        review_patch(self.registry, 2, "approve")
        sibling = preview_release(self.registry, "patch/2")
        self.publish(plan)
        with self.assertRaises(ValueError):
            self.publish(sibling)
        self.assertIn("已过期", patch_list(self.registry))
        self.assertEqual(self.file.read_text(), CHANGED)
        self.assertIn(SOURCE, show_draft(self.registry, 1))
        self.assertIn("+2. 核对分组总和。", show_patch(self.registry, 1))
        self.assertIn("已发布", patch_list(self.registry))
        self.assertEqual(
            self.db.execute(
                "SELECT draft_id,patch_id,reviewer FROM skill_releases"
            ).fetchall(),
            [(1, 1, "user")],
        )

    async def test_user_patch_preserves_owner_version_chain_and_rollback(self):
        item = self.register()
        self.registry.set_local_aliases(REF, ["核对清单"], version=1)
        before = self.registry.snapshot(REF)
        plan = await self.approve()
        self.assertIn("保留回滚点 v1", plan.details)
        self.publish(plan)
        current = self.registry.get(REF)
        self.assertEqual(
            (current.owner, current.origin, current.local_aliases),
            ("user", "user", ("核对清单",)),
        )
        self.assertEqual(self.file.read_text(), CHANGED)
        self.assertEqual(self.registry.snapshot(REF, version=1), before)
        snapshot = self.registry.snapshot(REF)
        self.assertEqual((snapshot.parent_version, snapshot.reason), (1, "learn:patch"))
        self.assertEqual(snapshot.rules[1].id, before.rules[1].id)
        self.assertEqual(snapshot.rules[1].revision, 2)
        self.assertFalse(self.registry.list())
        self.assertFalse(search_skills(self.registry, "guide"))
        self.assertEqual(
            self.db.execute(
                "SELECT enabled FROM skill_enable_events WHERE skill_id=? ORDER BY id",
                (item.id,),
            ).fetchall(),
            [(1,), (0,)],
        )
        self.registry.rollback(REF, 1, version=2)
        self.assertIn("未重复", self.publish(plan))
        self.assertEqual(self.file.read_text(), SOURCE)
        self.assertEqual(self.registry.get(REF).version, 3)
        self.assertIn("+2. 核对分组总和。", show_patch(self.registry, 1))

    async def test_duplicate_rule_text_keeps_exact_identity_across_move(self):
        self.register(SOURCE.replace("列出差异。", "阅读清单。"))
        old = self.registry.snapshot(REF).rules
        self.publish(await self.approve(instruction="把第1步移到第2步"))
        new = self.registry.snapshot(REF).rules
        self.assertEqual([r.id for r in new], [old[i].id for i in (1, 0, 2, 3)])

    async def test_approval_cannot_be_inferred_rebound_or_reused_after_revision(self):
        before = self.register()
        await propose_edit(self.registry, REF, EDIT)
        with self.assertRaises(ValueError):
            preview_release(self.registry, "patch/1")
        review_patch(self.registry, 1, "revise", text="核对分类")
        review_patch(self.registry, 2, "reject")
        for ref in (
            "patch/1",
            "patch/2",
            "draft/1",
            "patch/0",
            "patch/2/../1",
            "global/guide",
        ):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                preview_release(self.registry, ref)
        self.assertEqual(self.registry.get(REF), before)
        self.assertEqual(self.file.read_text(), SOURCE)
        self.no_release()

    async def test_stale_state_after_confirmation_changes_nothing(self):
        self.register()
        plan = await self.approve()
        for sql, restore in (
            ("UPDATE skills SET owner='agent'", "UPDATE skills SET owner='user'"),
            (
                "UPDATE skill_patches SET status='rejected'",
                "UPDATE skill_patches SET status='approved'",
            ),
            ("UPDATE skill_patches SET reviewed_at=NULL", None),
        ):
            ts = self.db.execute("SELECT reviewed_at FROM skill_patches").fetchone()[0]
            with self.db:
                self.db.execute(sql)
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.publish(plan)
            with self.db:
                if restore:
                    self.db.execute(restore)
                else:
                    self.db.execute("UPDATE skill_patches SET reviewed_at=?", (ts,))
        with (
            patch("lepus_agent.skills.preview.CHECKER_VERSION", "changed"),
            self.assertRaises(ValueError),
        ):
            self.publish(plan)
        for policy in (SkillPolicy(learning="off"), SkillPolicy(activation="off")):
            with self.assertRaises(ValueError):
                publish_release(
                    self.registry, plan.request, plan.confirmation, policy=policy
                )
        self.registry.set_enabled(REF, False, version=1)
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.file.write_text(SOURCE + "changed")
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.registry.scan()
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.assertEqual(self.file.read_text(), SOURCE + "changed")
        self.no_release()

    async def test_publish_revalidates_after_journal_is_written(self):
        self.register()
        plan = await self.approve()
        self.db.execute("""CREATE TRIGGER revoke AFTER INSERT ON skill_publications
            BEGIN UPDATE skill_patches SET status='rejected'; END""")
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.assertEqual(self.registry.resolve(REF).version, 1)
        self.assertEqual(self.file.read_text(), SOURCE)
        self.no_release()

    async def test_global_is_explicit_and_audit_stays_in_requesting_project(self):
        path = self.registry.global_dir / "guide" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(SOURCE)
        self.registry.register("global/guide")
        plan = await self.approve("global/guide")
        self.assertIn("影响所有项目", plan.details)
        other = SkillRegistry(self.db, self.home, self.root / "other")
        with self.assertRaises(ValueError):
            publish_release(other, plan.request, plan.confirmation)
        self.publish(plan)
        self.assertIn("暂无", release_list(other))
        self.assertEqual(other.snapshot("global/guide").document.source, CHANGED)
        self.assertFalse(other.get("global/guide").enabled)

    async def test_bundled_is_copied_to_project_without_mutating_package(self):
        package = self.root / "package"
        path = package / "bundled" / "guide" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(SOURCE)
        with patch("lepus_agent.skills.discovery.PACKAGE", package):
            self.registry = SkillRegistry(self.db, self.home, self.root)
            self.assertEqual(self.registry.scan(), ())
            original = self.registry.get("global/guide")
            plan = await self.approve("global/guide")
            self.assertEqual(plan.target, REF)
            self.publish(plan)
            self.assertEqual(path.read_text(), SOURCE)
            self.assertEqual(self.registry.get("global/guide"), original)
            self.assertEqual(self.file.read_text(), CHANGED)
            self.assertEqual(self.registry.scan(), ())

    async def test_imported_overlay_preserves_upstream_and_is_replayed(self):
        src = self.root / "source" / "SKILL.md"
        src.parent.mkdir()
        src.write_text(SOURCE)
        await install_skill(self.registry, InstallRequest("source"))
        self.publish(await self.approve())
        self.assertEqual(self.registry.get(REF).owner, "external")
        self.assertEqual(src.read_text(), SOURCE)
        self.assertEqual(
            self.db.execute("SELECT source FROM skill_packages").fetchone(), (SOURCE,)
        )
        self.assertEqual(
            self.db.execute("SELECT source FROM skill_overrides").fetchone(), (CHANGED,)
        )
        src.write_text(SOURCE.replace("阅读清单。", "读取目录。"))
        await stage_update(self.registry, REF, version=2)
        update = self.db.execute("SELECT source_id FROM skill_pending").fetchone()[0]
        apply_update(self.registry, REF, update, version=2)
        self.assertEqual(
            self.file.read_text(), CHANGED.replace("阅读清单。", "读取目录。")
        )

    async def test_imported_sidecar_dependency_stops_publication(self):
        src = self.root / "source" / "SKILL.md"
        src.parent.mkdir()
        src.write_text(SOURCE)
        (src.parent / "helper.py").write_text("ignored")
        await install_skill(self.registry, InstallRequest("source"))
        await propose_edit(self.registry, REF, "第1步改为执行 python helper.py")
        review_patch(self.registry, 1, "approve")
        with self.assertRaisesRegex(ValueError, "随附脚本"):
            preview_release(self.registry, "patch/1")
        self.assertEqual(self.file.read_text(), SOURCE)
        self.no_release()

    async def test_new_skill_never_overwrites_an_existing_file_or_link(self):
        await self.draft()
        plan = preview_release(self.registry, "draft/1")
        other = self.root / "other"
        other.mkdir()
        self.file.parent.parent.mkdir(parents=True)
        self.file.parent.symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.assertFalse(list(other.iterdir()))
        self.file.parent.unlink()
        self.file.parent.mkdir()
        self.file.write_text("foreign")
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.assertEqual(self.file.read_text(), "foreign")
        self.no_release()

    async def test_generation_never_runs_during_publish_and_failure_cannot_publish(
        self,
    ):
        provider = AsyncMock()

        async def generate(material, name):
            return await model_draft(material, name, provider)

        provider.complete.side_effect = ProviderTimeout("timeout")
        with self.assertRaises(ProviderTimeout):
            await create_draft(self.registry, Material("校验"), generate=generate)
        provider.complete.side_effect = None
        provider.complete.return_value = AssistantMessage("garbage")
        with self.assertRaises(ValueError):
            await create_draft(self.registry, Material("校验"), generate=generate)
        with self.assertRaises(ValueError):
            preview_release(self.registry, "draft/1")
        provider.complete.return_value = AssistantMessage(
            json.dumps(
                {
                    "name": "guide",
                    "description": "校验",
                    "when": "收到清单",
                    "steps": ["核对"],
                    "constraints": ["保留原文"],
                    "checks": ["一致"],
                }
            )
        )
        await create_draft(self.registry, Material("校验"), generate=generate)
        provider.complete.assert_awaited()
        self.assertEqual(provider.complete.await_args.kwargs["tools"], ())
        provider.complete.reset_mock()
        self.publish(preview_release(self.registry, "draft/1"))
        provider.complete.assert_not_awaited()
        self.assertEqual(self.registry.snapshot(REF).author, "agent")
        self.assertEqual(self.registry.get(REF).owner, "user")

    async def test_failure_after_replace_restores_draft_and_enabled_snapshot(self):
        await self.draft()
        draft = preview_release(self.registry, "draft/1")
        trigger = """CREATE TRIGGER stop BEFORE DELETE ON skill_publications
          WHEN EXISTS(SELECT 1 FROM skill_releases WHERE request='%s')
          BEGIN SELECT RAISE(ABORT,'interrupted'); END"""
        self.db.execute(trigger % "draft/1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.publish(draft)
        self.assertFalse(self.file.exists())
        self.assertIn("草稿 #1", draft_list(self.registry))
        self.no_release()
        self.db.execute("DROP TRIGGER stop")
        self.publish(draft)
        self.registry.set_enabled(REF, True, version=1)
        proposal = await self.approve()
        self.db.execute(trigger % "patch/1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.publish(proposal)
        self.assertEqual(self.file.read_text(), SOURCE)
        self.assertEqual(self.registry.resolve(REF).version, 1)
        self.assertTrue(search_skills(self.registry, "guide"))
        self.assertIn("已批准", patch_list(self.registry))
        self.assertNotIn("patch/1", release_list(self.registry))
        self.assertFalse(self.db.execute("SELECT * FROM skill_publications").fetchall())
        self.db.execute("DROP TRIGGER stop")
        self.publish(proposal)
        self.assertEqual(self.file.read_text(), CHANGED)

    async def test_v13_migration_preserves_unpublished_approval(self):
        home = self.root / "old"
        with (
            patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:13]),
            open_session(home, "v13") as session,
        ):
            reg = SkillRegistry(session.db, home, self.root)
            await create_draft(reg, Material(SOURCE))
            await propose_edit(reg, "draft/1", EDIT)
            review_patch(reg, 1, "approve")
        with open_session(home, "v14") as session:
            reg = SkillRegistry(session.db, home, self.root)
            self.assertIn("暂无", release_list(reg))
            plan = preview_release(reg, "patch/1")
            publish_release(reg, plan.request, plan.confirmation)
            self.assertEqual(reg.snapshot(REF).document.source, CHANGED)
            self.assertFalse(reg.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_confirmation_cannot_transfer_to_another_profile_or_evidence(self):
        await self.draft()
        plan = preview_release(self.registry, "draft/1")
        other_home = self.root / "profile-b"
        with open_session(other_home, "other") as session:
            other = SkillRegistry(session.db, other_home, self.root)
            await create_draft(other, Material(SOURCE))
            with self.assertRaisesRegex(ValueError, "确认码"):
                publish_release(other, "draft/1", plan.confirmation)
        with self.db:
            self.db.execute("UPDATE skill_candidates SET evidence='changed'")
        with self.assertRaisesRegex(ValueError, "确认码"):
            self.publish(plan)
        self.no_release()

    async def test_another_creator_wins_the_directory_even_with_identical_bytes(self):
        await self.draft()
        plan = preview_release(self.registry, "draft/1")

        def concurrent_write():
            self.file.parent.mkdir(parents=True)
            self.file.write_text(SOURCE)

        self.db.create_function("concurrent_write", 0, concurrent_write)
        self.db.execute("""CREATE TRIGGER race AFTER INSERT ON skill_publications
                            BEGIN SELECT concurrent_write(); END""")
        with self.assertRaises(ValueError):
            self.publish(plan)
        self.assertEqual(self.file.read_text(), SOURCE)
        self.assertFalse(self.registry.list(include_disabled=True))
        self.no_release()
