"""Calendar and notification semantics independent of providers and wall-clock time."""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.schedules.commands import run_summary


class LocalSchedules(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"home": root / ".data", "workspace": root}
        self.at = datetime(2030, 1, 4, 23, 0, tzinfo=UTC)
        self.model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("完成")))

    async def test_one_time_delivery_without_model_or_synthetic_chat(self):
        plan = api.create_reminder("取快递", at=self.at, **self.scope)
        self.assertEqual(plan.kind, "reminder")
        self.assertNotIn("取快递", repr(plan))
        before = (self.at - timedelta(seconds=1)).timestamp
        self.assertFalse(
            await api.run_due_schedules(self.model, now=before, **self.scope)
        )
        first, second = await asyncio.gather(
            api.run_due_schedules(now=self.at.timestamp, **self.scope),
            api.run_due_schedules(self.model, now=self.at.timestamp, **self.scope),
        )
        (run,) = first + second
        self.assertEqual(run.status, "reminded")
        self.assertIsNone(run.task_number)
        self.assertIn("提醒", run_summary(run))
        self.assertEqual(api.schedule_result(1, **self.scope), "取快递")
        (notice,) = api.list_schedule_notices(**self.scope)
        self.assertNotIn("取快递", repr(notice))
        self.assertEqual(
            api.read_schedule_notice(
                notice.number, mark_read=True, **self.scope
            ).answer,
            "取快递",
        )
        self.assertFalse(api.list_schedule_notices(**self.scope))
        self.assertFalse(api.list_tasks(**self.scope))
        self.model.complete.assert_not_awaited()
        with api.open_state(self.scope["home"]) as db:
            for table in (
                "turns",
                "run_events",
                "memory_inbox",
                "skill_observed_turns",
            ):
                self.assertEqual(
                    db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                )
            self.assertIsNone(db.execute("SELECT prompt FROM schedules").fetchone()[0])

    async def test_local_only_pass_never_consumes_due_model_work(self):
        api.create_schedule("检索", at=self.at, **self.scope)
        api.create_reminder("起身", at=self.at, **self.scope)
        (notice,) = await api.run_due_schedules(now=self.at.timestamp, **self.scope)
        self.assertEqual(notice.schedule_number, 2)
        self.assertFalse(api.list_schedule_runs(1, **self.scope))
        (run,) = await api.run_due_schedules(
            self.model, now=self.at.timestamp, **self.scope
        )
        self.assertEqual(run.schedule_number, 1)
        self.model.complete.assert_awaited_once()

    async def test_offline_weekdays_rolls_to_monday_with_timezone(self):
        cal = api.Daily("08:30", zone="Asia/Shanghai", weekdays=True)
        # Saturday morning in Shanghai.
        plan = api.create_reminder("站会", at=self.at, calendar=cal, **self.scope)
        monday = datetime(2030, 1, 7, 0, 30, tzinfo=UTC)
        self.assertEqual(plan.next_at, monday)
        self.assertEqual(api.list_schedules(**self.scope)[0].calendar, cal)
        sunday = monday + timedelta(days=13)
        (run,) = await api.run_due_schedules(
            self.model, now=sunday.timestamp, **self.scope
        )
        self.assertEqual(run.due_at, monday + timedelta(days=11))
        self.assertEqual(
            api.list_schedules(**self.scope)[0].next_at, monday + timedelta(days=14)
        )
        self.assertFalse(
            await api.run_due_schedules(now=sunday.timestamp, **self.scope)
        )
        self.model.complete.assert_not_awaited()

    async def test_spring_gap_skips_and_fall_fold_never_repeats(self):
        new_york = "America/New_York"
        spring = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
        fall = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
        prompt = api.create_schedule(
            "每天", at=spring, calendar=api.Daily("02:30", zone=new_york), **self.scope
        )
        self.assertEqual(prompt.next_at, datetime(2026, 3, 9, 6, 30, tzinfo=UTC))
        api.cancel_schedule(1, **self.scope)
        plan = api.create_reminder(
            "重复时间",
            at=fall,
            calendar=api.Daily("01:30", zone=new_york),
            **self.scope,
        )
        self.assertEqual(plan.next_at, fall + timedelta(hours=5, minutes=30))
        later = fall + timedelta(hours=6, minutes=30)
        (run,) = await api.run_due_schedules(now=later.timestamp, **self.scope)
        self.assertEqual(run.due_at, plan.next_at)
        self.assertEqual(
            api.list_schedules(**self.scope)[0].next_at, later + timedelta(days=1)
        )
        self.assertFalse(await api.run_due_schedules(now=later.timestamp, **self.scope))

    def test_invalid_calendar_combinations_cannot_leave_a_plan(self):
        for clock in ("8:60", "25:00", "12:00:30", "00", "now"):
            with self.assertRaises(ValueError):
                api.Daily(clock, zone="UTC")
        for zone in ("../etc/passwd", "No/Such", ""):
            with self.assertRaises(ValueError):
                api.Daily("09:30", zone=zone)
        with self.assertRaises(ValueError):
            api.create_reminder(
                "x",
                at=self.at,
                calendar=api.Daily("09:00"),
                interval_seconds=60,
                **self.scope,
            )
        self.assertFalse(api.list_schedules(**self.scope))
