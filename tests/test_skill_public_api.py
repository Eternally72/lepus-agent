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
