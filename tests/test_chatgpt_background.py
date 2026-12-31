import asyncio
import json
import os
import unittest
from contextlib import chdir
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2

from lepus_agent import api
from lepus_agent.commands.models import manage_model
from lepus_agent.commands.registry import parse
from lepus_agent.provider.chatgpt.catalog import Model, select_model
from lepus_agent.provider.chatgpt.oauth import sign_in
from lepus_agent.terminal import Conversation
from tests.chatgpt_case import ChatGPTCase
from tests.test_chatgpt_responses import response, text_item
from tests.test_chatgpt_selection import MODELS, RESPONSES


class BackgroundTests(ChatGPTCase, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(chdir(self.work))
        self.calls = []
        self.answer = "收到"

        def reply(req):
            self.calls.append(json.loads(req.content)["model"])
            return httpx2.Response(
                200,
                text=response(text_item(self.answer)),
                headers={"Content-Type": "text/event-stream"},
            )

        self.extra[RESPONSES] = reply
        self.extra[MODELS] = lambda r: httpx2.Response(
            200,
            json={
                "models": [
                    {"slug": "light", "display_name": "Light", "visibility": "list"}
                ]
            },
        )
        await sign_in(self.home, self.browser)
        select_model(self.home, self.issued, Model("main", "Main"))
        self.chat = Conversation("demo", {})

    async def select(self, mode=""):
        ui = AsyncMock()
        ui.choose.return_value = 2
        return await manage_model(
            self.home, parse("/model background " + mode, "cli"), ui
        )

    async def ask(self, text):
        await self.chat.send(text, AsyncMock(), lambda _: None)

    async def test_memory_defaults_to_manual_then_uses_only_the_chosen_plan_model(self):
        await self.ask("周末去机场。")
        self.answer = '{"title":"出行","summary":"用户计划周末去机场。","takeaway":""}'
        await asyncio.sleep(0.02)
        await self.chat.memory_jobs.check(min_age=0.001)
        self.assertEqual(self.calls, ["main"])
        self.assertIn("light", await self.select())
        await self.chat.memory_jobs.check(min_age=0.001)
        self.assertEqual(self.calls, ["main", "light"])
        self.assertIn("周末去机场", self.chat.session_details("episodes"))
        await self.select("off")
        self.answer = "收到"
        await self.ask("我喜欢喝绿茶。")
        self.answer = '{"title":"绿茶","summary":"用户喜欢喝绿茶。","takeaway":""}'
        await self.chat.memory_jobs.run()
        self.assertEqual(self.calls, ["main", "light", "main", "main"])

    async def test_off_does_not_claim_due_schedules_and_resuming_uses_background(self):
        scope = {"home": self.home, "workspace": self.work}
        schedule = api.create_schedule(
            "列出今日事项", at=datetime.now(UTC) - timedelta(minutes=2), **scope
        )
        with self.assertRaisesRegex(ValueError, "/model background"):
            await self.chat.schedule_command("/schedule run", lambda _: None)
        self.assertEqual(api.list_schedule_runs(schedule.number, **scope), [])
        self.assertEqual(self.calls, [])
        await self.select()
        await self.chat.schedule_command("/schedule run", lambda _: None)
        self.assertEqual(self.calls, ["light"])
        self.assertEqual(api.schedule_result(schedule.number, **scope), "收到")

    async def test_optional_skill_observation_has_its_own_model_and_no_automatic_paid_fallback(
        self,
    ):
        from lepus_agent.application.runtime import open_session
        from lepus_agent.skills import SkillRegistry

        os.environ.update(LEPUS_SKILL_LEARNING="review", LEPUS_MEMORY_WRITE="off")
        with open_session(self.home, "fixture") as session:
            registry = SkillRegistry(session.db, self.home, self.work)
            file = registry.global_dir / "guide" / "SKILL.md"
            file.parent.mkdir(parents=True)
            file.write_text("---\nname: guide\ndescription: 整理清单\n---\n整理步骤")
            item = registry.register("global/guide")
            registry.set_enabled(item.ref, True, version=item.version)
        for session_id in ("first", "second"):
            self.chat = Conversation(session_id, {})
            if session_id == "second":
                await self.select()
            await self.ask("$guide 汇总清单")
            self.answer = '{"quote":"先按标签分组"}'
            await self.ask("不对，应该先按标签分组。")
        self.assertEqual(self.calls, ["main", "main", "main", "main", "light"])

    async def test_disabling_background_in_another_terminal_stops_only_background(self):
        await self.select("same")
        settings = api.Settings.load()
        messages = [api.TextMessage("user", "检查开关")]
        async with (
            api.openai_provider(settings.for_background()) as job,
            api.openai_provider(settings) as foreground,
        ):
            await self.select("off")
            with self.assertRaisesRegex(api.ProviderError, "/model"):
                await job.complete(messages)
            self.assertEqual(self.calls, [])
            self.assertEqual((await foreground.complete(messages)).content, "收到")
            self.assertEqual(self.calls, ["main"])

    async def test_old_foreground_cannot_borrow_a_background_only_model(self):
        select_model(self.home, self.issued, Model("light", "Light"))
        await self.select()
        messages = [api.TextMessage("user", "检查切换")]
        async with api.openai_provider(api.Settings.load()) as old:
            select_model(self.home, self.issued, Model("main", "Main"))
            with self.assertRaisesRegex(api.ProviderError, "/model"):
                await old.complete(messages)
            self.assertEqual(self.calls, [])
        async with api.openai_provider(api.Settings.load().for_background()) as job:
            self.assertEqual((await job.complete(messages)).content, "收到")
            self.assertEqual(self.calls, ["light"])
