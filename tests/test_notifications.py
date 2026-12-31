"""Desktop delivery is optional. The local inbox remains authoritative."""

import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from lepus_agent import api


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"home": root / "profile", "workspace": root}
        self.time = datetime(2030, 1, 1, 8, 0, tzinfo=UTC).timestamp()
        self.notify = AsyncMock(return_value=True)

    def remind(self, body):
        return api.create_reminder(
            body, at=datetime.fromtimestamp(self.time, UTC), **self.scope
        )

    async def run_once(self):
        async def stop(_):
            api.stop_runtime(**self.scope)

        await api.serve_runtime(
            notify=self.notify, now=lambda: self.time, wait=stop, **self.scope
        )

    async def test_only_new_unread_items_after_opt_in_are_announced_once(self):
        self.assertFalse(api.notification_status(**self.scope).enabled)
        self.assertFalse(self.scope["home"].exists())
        self.remind("之前的提醒")
        await self.run_once()
        self.notify.assert_not_awaited()
        api.set_notifications(True, **self.scope)
        self.remind("个人体检")
        self.remind("机密会议")
        self.remind("我已读过")
        await api.run_due_schedules(now=lambda: self.time, **self.scope)
        api.read_schedule_notice(4, mark_read=True, **self.scope)
        self.assertEqual(api.notification_status(**self.scope).pending, 2)
        await self.run_once()
        self.notify.assert_awaited_once_with(api.DesktopNotice(count=2, reviews=0))
        self.assertEqual(api.notification_status(**self.scope).pending, 0)
        self.time += 180
        await self.run_once()
        self.notify.assert_awaited_once()
        self.assertEqual(len(api.list_schedule_notices(**self.scope)), 3)
        self.assertEqual(api.read_schedule_notice(2, **self.scope).answer, "个人体检")

    async def test_quiet_hours_across_midnight_coalesce_only_still_unread_items(self):
        api.set_notifications(True, **self.scope)
        api.set_quiet_hours("22:00", "08:00", zone="Asia/Shanghai", **self.scope)
        self.time = datetime(2030, 1, 1, 14, 0, tzinfo=UTC).timestamp()
        self.remind("夜间已读")
        self.remind("夜间未读")
        await self.run_once()
        api.read_schedule_notice(1, mark_read=True, **self.scope)
        self.time += 9 * 3600 + 3599
        self.remind("清晨未读")
        await self.run_once()
        self.notify.assert_not_awaited()
        self.assertEqual(api.notification_status(**self.scope).pending, 2)
        self.time += 1
        await self.run_once()
        self.notify.assert_awaited_once_with(api.DesktopNotice(count=2, reviews=0))
        for start, end, zone in [
            ("24:01", "09:00", "UTC"),
            ("01:00", "01:00", "UTC"),
            ("08:00", "09:00", "?"),
        ]:
            with self.assertRaises(ValueError):
                api.set_quiet_hours(start, end, zone=zone, **self.scope)
        api.set_quiet_hours(None, None, **self.scope)
        self.assertIsNone(api.notification_status(**self.scope).quiet)

    async def test_offline_delivery_backs_off_and_picks_up_new_unread_on_retry(self):
        api.set_notifications(True, **self.scope)
        self.remind("测试1")
        self.notify.side_effect = [False, False, True]
        await self.run_once()
        self.assertEqual(api.notification_status(**self.scope).pending, 1)
        self.time += 29
        self.remind("测试2")
        await self.run_once()
        self.notify.assert_awaited_once()
        self.time += 1
        await self.run_once()
        self.assertEqual(self.notify.await_args.args[0].count, 2)
        api.read_schedule_notice(1, mark_read=True, **self.scope)
        self.time += 120
        await self.run_once()
        self.assertEqual(self.notify.await_args.args[0].count, 1)
        status = api.notification_status(**self.scope)
        self.assertEqual((status.pending, status.failures), (0, 0))
        self.assertEqual(status.last_result, "accepted")

    async def test_ambiguous_callback_or_repeat_refusal_cannot_spam_or_stop_inbox(self):
        self.notify.side_effect = [TimeoutError("private"), False, False, False, True]
        api.set_notifications(True, **self.scope)
        self.remind("已提交但回执不明")
        await self.run_once()
        self.assertEqual(api.notification_status(**self.scope).last_result, "unknown")
        self.remind("可重试")
        for seconds in (30, 30, 120, 600):
            self.time += seconds
            await self.run_once()
        self.assertTrue(api.notification_status(**self.scope).suspended)
        self.assertEqual(self.notify.await_count, 4)
        api.set_notifications(True, **self.scope)
        await self.run_once()
        self.assertEqual(
            [call.args[0].count for call in self.notify.await_args_list], [1] * 5
        )
        self.assertEqual(api.notification_status(**self.scope).pending, 0)
        self.assertEqual(len(api.list_schedule_notices(**self.scope)), 2)

    async def test_settings_and_inflight_receipts_do_not_affect_another_project(self):
        other = {**self.scope, "workspace": self.scope["workspace"] / "other"}

        async def turn_off(notice):
            api.set_notifications(False, **self.scope)
            return False

        api.set_notifications(True, **self.scope)
        self.notify.side_effect = turn_off
        self.remind("提醒")
        await self.run_once()
        self.assertFalse(api.notification_status(**self.scope).enabled)
        self.assertFalse(api.notification_status(**other).enabled)
        api.set_notifications(True, **self.scope)
        self.assertEqual(api.notification_status(**self.scope).failures, 0)
        self.time += 100
        await self.run_once()
        self.notify.assert_awaited_once()

    async def test_missing_time_zone_silences_alerts_without_losing_local_delivery(
        self,
    ):
        from unittest.mock import patch
        from zoneinfo import ZoneInfoNotFoundError

        api.set_notifications(True, **self.scope)
        api.set_quiet_hours("19:00", "07:00", zone="Asia/Shanghai", **self.scope)
        self.remind("不会丢")
        with patch(
            "lepus_agent.schedules.calendar.ZoneInfo",
            side_effect=ZoneInfoNotFoundError(),
        ):
            await self.run_once()
            self.notify.assert_not_awaited()
            status = api.notification_status(**self.scope)
            self.assertFalse(status.quiet_zone_available)
            self.assertEqual(status.pending, 1)
        self.assertEqual(api.read_schedule_notice(1, **self.scope).answer, "不会丢")
        await self.run_once()
        self.notify.assert_awaited_once_with(api.DesktopNotice(1, 0))

    async def test_cancelled_desktop_callback_is_not_worker_cancellation(self):
        import asyncio

        api.set_notifications(True, **self.scope)
        self.notify.side_effect = asyncio.CancelledError()
        self.remind("回执不明")
        await self.run_once()
        status = api.notification_status(**self.scope)
        self.assertEqual((status.last_result, status.pending), ("unknown", 0))
        await self.run_once()
        self.notify.assert_awaited_once()
        self.assertEqual(api.read_schedule_notice(1, **self.scope).answer, "回执不明")
