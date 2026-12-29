"""Local delivery of scheduled answers, including interrupted runs."""

import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api

START = datetime(2030, 3, 1, 9, tzinfo=UTC)


class InboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "profile"
        self.work = root / "project"
        self.work.mkdir()
        self.scope = {"home": self.home, "workspace": self.work}
        self.other = {"home": self.home, "workspace": root}
        self.model = Mock(complete=AsyncMock())

    async def test_an_answer_can_be_read_and_acknowledged_on_a_later_visit(self):
        self.assertEqual(api.list_schedule_notices(**self.scope), [])
        self.assertFalse(self.home.exists())
        api.create_schedule("核对专用计划", at=START, **self.scope)
        self.model.complete.return_value = api.AssistantMessage("已找到蓝色笔记本")
        (result,) = await api.run_due_schedules(
            self.model, now=START.timestamp, **self.scope
        )
        (notice,) = api.list_schedule_notices(**self.scope)
        self.assertEqual(notice.run, result)
        self.assertTrue(notice.unread)
        self.assertIsNone(notice.answer)
        self.assertNotIn("专用计划", repr(notice))
        self.assertEqual(api.list_schedule_notices(**self.other), [])
        with self.assertRaises(ValueError):
            api.read_schedule_notice(notice.number, mark_read=True, **self.other)
        opened = api.read_schedule_notice(notice.number, **self.scope)
        self.assertEqual(opened.answer, "已找到蓝色笔记本")
        self.assertNotIn("笔记本", repr(opened))
        self.assertEqual(api.list_schedule_notices(**self.scope), [notice])
        for _ in range(2):
            received = api.read_schedule_notice(
                notice.number, mark_read=True, **self.scope
            )
            self.assertEqual(received.answer, opened.answer)
            self.assertFalse(received.unread)
        self.assertEqual(api.list_schedule_notices(**self.scope), [])
        (archived,) = api.list_schedule_notices(unread_only=False, **self.scope)
        self.assertEqual(archived.number, notice.number)
        self.assertFalse(archived.unread)
        self.assertEqual(len(api.list_tasks(**self.scope)), 1)
        self.model.complete.assert_awaited_once()

    async def test_live_job_is_invisible_and_failed_job_has_no_previous_answer(self):
        api.create_schedule("巡检", at=START, interval_seconds=60, **self.scope)
        self.model.complete.return_value = api.AssistantMessage("旧答复")
        await api.run_due_schedules(self.model, now=START.timestamp, **self.scope)
        (old,) = api.list_schedule_notices(**self.scope)

        async def fail(*args, **kwargs):
            self.assertEqual(api.list_schedule_notices(**self.scope), [old])
            with self.assertRaises(ValueError):
                api.read_schedule_notice(old.number + 1, mark_read=True, **self.scope)
            raise api.ProviderError("临时失败")

        self.model.complete.side_effect = fail
        await api.run_due_schedules(
            self.model, now=lambda: START.timestamp() + 60, **self.scope
        )
        (new,) = api.list_schedule_notices(**self.scope, limit=1)
        self.assertEqual(new.run.status, "failed")
        self.assertIsNone(api.read_schedule_notice(new.number, **self.scope).answer)
        self.assertEqual(
            api.list_schedule_notices(**self.scope, before=new.number), [old]
        )
        self.assertEqual(
            api.read_schedule_notice(old.number, **self.scope).answer, "旧答复"
        )

    def test_invalid_notice_options_do_not_create_a_profile(self):
        for bad in [0, -1, True, 2**63, "1"]:
            with self.assertRaises(ValueError):
                api.list_schedule_notices(before=bad, **self.scope)
            with self.assertRaises(ValueError):
                api.read_schedule_notice(bad, **self.scope)
        for params in ({"limit": True}, {"limit": 101}, {"unread_only": "no"}):
            with self.assertRaises(ValueError):
                api.list_schedule_notices(**params, **self.scope)
        for mark in (True, False, "yes"):
            with self.assertRaises(ValueError):
                api.read_schedule_notice(1, mark_read=mark, **self.scope)
        self.assertFalse(self.home.exists())
