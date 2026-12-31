import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from lepus_agent import api


class SkillReviewAPI(unittest.IsolatedAsyncioTestCase):
    async def test_turn_review_publication_and_separate_enable(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / "home"
        provider = AsyncMock()
        provider.complete.return_value = api.AssistantMessage("检查锁文件")
        await api.run_agent(
            "准备交付", provider, home=home, workspace=root, session_id="train"
        )
        with api.open_registry(home, workspace=root) as registry:
            material = api.skill_material_from_turns(registry, "train", "last")
            with self.assertRaises(ValueError):
                await api.create_skill_draft(
                    registry, material, policy=api.SkillPolicy(learning="off")
                )
            await api.create_skill_draft(registry, material, name="ship")
            preview = api.preview_skill_release(registry, "draft/1")
            self.assertIn("检查锁文件", preview.details)
            with self.assertRaises(ValueError):
                api.publish_skill(registry, preview.request, "wrong")
            self.assertFalse(registry.list(include_disabled=True))
            api.publish_skill(registry, preview.request, preview.confirmation)
            item = registry.get("project/ship")
            self.assertFalse(item.enabled)
            registry.set_enabled(item.ref, True, version=item.version)
            self.assertTrue(registry.get(item.ref).enabled)
        provider.complete.assert_awaited_once()

    async def test_feedback_between_teaching_and_publication_keeps_draft_reversible(
        self,
    ):
        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / "home"
        scope = {"home": home, "workspace": root}
        provider = AsyncMock()
        provider.complete.return_value = api.AssistantMessage("检查锁文件")
        await api.run_agent("准备交付", provider, session_id="teach", **scope)
        with api.open_registry(**scope) as registry:
            material = api.skill_material_from_turns(registry, "teach", "last")
            await api.create_skill_draft(registry, material, name="deliver")
            preview = api.preview_skill_release(registry, "draft/1")
            api.record_task_feedback(1, "unhelpful", **scope)
            with self.assertRaisesRegex(ValueError, "示范"):
                api.publish_skill(registry, preview.request, preview.confirmation)
            self.assertFalse(registry.list(include_disabled=True))
            with self.assertRaisesRegex(ValueError, "示范"):
                api.skill_material_from_turns(registry, "teach", "1")
            with self.assertRaisesRegex(ValueError, "示范"):
                await api.create_skill_draft(registry, material, name="carry")
            api.record_task_feedback(1, None, **scope)
            api.publish_skill(registry, preview.request, preview.confirmation)
            self.assertFalse(registry.get("project/deliver").enabled)
        provider.complete.assert_awaited_once()

    async def test_upgrade_recovers_old_feedback_without_new_approval(self):
        from tests.legacy import schema_at

        root = Path(self.enterContext(TemporaryDirectory()))
        scope = {"home": root / "profile", "workspace": root}
        provider = AsyncMock()
        provider.complete.return_value = api.AssistantMessage("阅读清单")
        with schema_at(76):
            await api.run_agent("核查交接", provider, session_id="teach", **scope)
            with api.open_registry(**scope) as registry:
                material = api.skill_material_from_turns(registry, "teach", "last")
                await api.create_skill_draft(registry, material, name="prepare")
                preview = api.preview_skill_release(registry, "draft/1")
                api.publish_skill(registry, preview.request, preview.confirmation)
                item = registry.set_enabled(preview.target, True, version=1)
                api.record_task_feedback(1, "unhelpful", **scope)
                self.assertEqual(registry.list(), [item])
        with api.open_registry(**scope) as upgraded:
            self.assertFalse(upgraded.list())
            self.assertTrue(upgraded.get(item.id).held)
            api.record_task_feedback(1, None, **scope)
            self.assertEqual(upgraded.list(), [item])
        provider.complete.assert_awaited_once()
