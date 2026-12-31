"""Exercise real locks, durable plans and the public interface on a virtual clock."""

import asyncio
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.project = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"home": self.project / ".data", "workspace": self.project}
        self.at = datetime(2032, 4, 1, 9, 30, tzinfo=UTC)
        self.time = self.at.timestamp()
        self.model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("好")))
        self.iterations = 0

    def now(self):
        return self.time

    async def serve(self, wait):
        async def tick(seconds):
            self.iterations += 1
            self.assertLess(self.iterations, 20)
            self.time += seconds
            await wait(seconds)

        await api.serve_runtime(self.model, **self.scope, now=self.now, wait=tick)

    async def test_three_months_across_sleep_restart_and_daylight_saving(self):
        from tests.scenarios.personal_runtime import trial

        result = await trial(self.project)
        self.assertEqual(result["schedule_notices"], 97)
        self.assertEqual(result["model_requests"], 14)
        self.assertEqual(result["turns"], 13)

    async def test_idle_no_client_sleep_wake_and_stop(self):
        self.assertEqual(api.runtime_status(**self.scope).state, "stopped")
        self.assertFalse(self.scope["home"].exists())
        other = {**self.scope, "workspace": self.project / "another"}

        async def step(delay):
            state = api.runtime_status(**self.scope)
            self.assertEqual(api.runtime_status(**other).state, "stopped")
            if self.iterations == 1:
                self.assertEqual(state.state, "idle")
                with self.assertRaisesRegex(ValueError, "运行"):
                    await api.serve_runtime(self.model, **self.scope)
                api.sleep_runtime(**self.scope)
                api.create_schedule("一", at=self.at, **self.scope)
                api.create_schedule("二", at=self.at, **other)
            elif self.iterations < 5:
                self.assertEqual(state.state, "sleeping")
                self.model.complete.assert_not_awaited()
                self.assertEqual(api.list_schedule_runs(1, **self.scope), [])
            elif self.iterations == 5:
                api.wake_runtime(**self.scope)
            else:
                self.model.complete.assert_awaited_once()
                api.stop_runtime(**self.scope)

        await self.serve(step)
        self.assertEqual(api.runtime_status(**self.scope).state, "stopped")
        self.assertFalse(api.list_schedule_runs(2, **other))
        self.assertEqual(len(api.list_schedule_notices(**self.scope)), 1)

    async def test_timed_sleep_coalesces_and_keeps_the_interval_anchor(self):
        async def step(delay):
            if self.iterations == 1:
                api.sleep_runtime(until=self.at + timedelta(seconds=18), **self.scope)
                api.create_schedule("一", interval_seconds=60, at=self.at, **self.scope)
            elif self.iterations == 2:
                self.model.complete.assert_not_awaited()
                self.time += 3610
            else:
                api.stop_runtime(**self.scope)

        await self.serve(step)
        self.model.complete.assert_awaited_once()
        (run,) = api.list_schedule_runs(1, **self.scope)
        self.assertEqual(run.due_at, self.at + timedelta(hours=1))
        self.assertEqual(
            api.list_schedules(**self.scope)[0].next_at,
            self.at + timedelta(hours=1, minutes=1),
        )

    async def test_stop_during_model_does_not_claim_a_second_job(self):
        async def respond(*args, **kwargs):
            self.assertEqual(api.runtime_status(**self.scope).state, "busy")
            api.stop_runtime(**self.scope)
            return api.AssistantMessage("第一项")

        self.model.complete.side_effect = respond
        for prompt in ("一", "二"):
            api.create_schedule(prompt, at=self.at, **self.scope)
        await asyncio.wait_for(
            api.serve_runtime(self.model, **self.scope, now=self.now), 2
        )
        self.assertFalse(api.list_schedule_runs(2, **self.scope))
        self.assertEqual(api.schedule_result(1, **self.scope), "第一项")
        self.model.complete.assert_awaited_once()

    async def test_cancel_releases_lock_and_stale_status_is_not_alive(self):
        async def interrupt(_):
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.serve(interrupt)
        self.assertEqual(api.runtime_status(**self.scope).state, "stopped")
        with api.open_state(self.scope["home"]) as db:
            db.execute("UPDATE schedule_runtime SET phase='busy'")
            db.commit()
        self.assertEqual(api.runtime_status(**self.scope).state, "interrupted")
        with self.assertRaises(ValueError):
            api.sleep_runtime(**self.scope)
        self.model.complete.assert_not_awaited()

    async def test_local_delivery_does_not_wait_for_a_slow_provider_or_start_a_second_model(
        self,
    ):
        async def delayed(*args, **kwargs):
            self.time += 65
            for _ in range(60):
                await asyncio.sleep(0.01)
                if api.list_schedule_notices(**self.scope):
                    break
            notices = api.list_schedule_notices(**self.scope)
            self.assertEqual([item.run.status for item in notices], ["reminded"])
            status = api.runtime_status(**self.scope)
            self.assertTrue(status.busy)
            self.assertEqual(status.heartbeat.timestamp(), self.time)
            api.stop_runtime(**self.scope)
            return api.AssistantMessage("done")

        api.create_schedule("slow", at=self.at, **self.scope)
        api.create_schedule("later", at=self.at + timedelta(seconds=35), **self.scope)
        api.create_reminder("喝水", at=self.at + timedelta(seconds=30), **self.scope)
        self.model.complete.side_effect = delayed
        with patch("lepus_agent.application.service.POLL_SECONDS", 0.01):
            await self.serve(AsyncMock())
        self.model.complete.assert_awaited_once()
        self.assertFalse(api.list_schedule_runs(2, **self.scope))
        self.assertEqual(len(api.list_schedule_runs(3, **self.scope)), 1)

    async def test_reminder_still_arrives_during_model_configuration_backoff(self):
        from lepus_agent.application.service import serve

        api.create_schedule("needs model", at=self.at, **self.scope)
        api.create_reminder("喝水", at=self.at + timedelta(seconds=5), **self.scope)
        start = AsyncMock(side_effect=ValueError("missing configuration"))

        async def wait(delay):
            self.time += delay
            if self.time >= self.at.timestamp() + 10:
                self.assertEqual(api.runtime_status(**self.scope).state, "unavailable")
                self.assertEqual(
                    api.read_schedule_notice(1, **self.scope).answer, "喝水"
                )
                api.stop_runtime(**self.scope)

        with self.assertLogs("lepus_agent.application.service"):
            await serve(**self.scope, dispatch=start, now=self.now, wait=wait)
        start.assert_awaited_once()
        self.assertFalse(api.list_schedule_runs(1, **self.scope))

    async def test_idle_local_host_never_marks_model_only_plans_as_dispatched(self):
        from lepus_agent.application.scheduling import run_due_schedules

        api.create_schedule("later", at=self.at, **self.scope)

        async def wait(delay):
            api.stop_runtime(**self.scope)

        with patch(
            "lepus_agent.application.service.run_due_schedules", wraps=run_due_schedules
        ) as dispatch:
            await api.serve_runtime(None, **self.scope, now=self.now, wait=wait)
        dispatch.assert_not_awaited()
        self.assertFalse(api.list_schedule_runs(1, **self.scope))

    async def test_temporary_database_lock_does_not_end_the_worker_or_duplicate_a_due_item(
        self,
    ):
        home = self.scope["home"]
        api.create_reminder("轮到我了", at=self.at + timedelta(seconds=5), **self.scope)
        with api.open_state(home) as writer, api.open_state(home) as control:
            control.execute("PRAGMA busy_timeout=0")

            async def step(delay):
                if self.iterations == 1:
                    writer.execute("BEGIN EXCLUSIVE")
                elif self.iterations == 2:
                    writer.rollback()
                else:
                    api.stop_runtime(**self.scope)

            with (
                patch(
                    "lepus_agent.application.service.open_state",
                    return_value=nullcontext(control),
                ),
                self.assertLogs("lepus_agent.application.service"),
            ):
                await self.serve(step)

        self.assertEqual(len(api.list_schedule_runs(1, **self.scope)), 1)
        self.assertEqual(api.read_schedule_notice(1, **self.scope).answer, "轮到我了")
        self.assertEqual(api.runtime_status(**self.scope).state, "stopped")
        self.model.complete.assert_not_awaited()

    def test_lock_probe_distinguishes_a_stale_marker_from_a_live_owner(self):
        from lepus_agent.storage import locks

        home = self.scope["home"]
        marker = home / "locks" / "worker.lock"
        with patch.object(locks, "os") as platform:
            platform.name = "nt"
            self.assertFalse(locks.lock_held(home, "worker"))
            self.assertFalse(home.exists())
            with locks.exclusive_lock(home, "worker", busy="busy"):
                self.assertTrue(locks.lock_held(home, "worker"))
            marker.write_text("stale")
            self.assertFalse(locks.lock_held(home, "worker"))
            self.assertEqual(marker.read_text(), "stale")

    async def test_invalid_control_is_read_only(self):
        with self.assertRaises(ValueError):
            api.sleep_runtime(until=datetime(2032, 1, 1), **self.scope)
        with self.assertRaises(ValueError):
            api.wake_runtime(**self.scope)
        self.assertFalse(self.scope["home"].exists())

    def test_background_grants_cannot_grow_after_launch(self):
        from lepus_agent.lepus_cli.worker import intersect

        denied = api.Permission.DENY
        granted = api.tool_grants("workspace", {"read_file": denied})
        now = api.tool_grants("git,web", {"web_fetch": api.Permission.ALLOW})
        result = intersect(granted, now)
        for name in ("git_diff", "web_fetch", "list_files", "read_file"):
            self.assertEqual(result[name], denied)
        self.assertEqual(
            intersect({"current_time": "ask"}, granted)["current_time"],
            api.Permission.ASK,
        )

    async def test_pausing_mid_batch_persists_remaining_item_until_wake(self):
        times = []

        async def respond(*args, **kwargs):
            times.append(self.time)
            if len(times) == 1:
                api.sleep_runtime(**self.scope)
            else:
                api.stop_runtime(**self.scope)
            return api.AssistantMessage("收到")

        self.model.complete.side_effect = respond
        for prompt in ("一", "二"):
            api.create_schedule(prompt, at=self.at, **self.scope)

        async def step(delay):
            self.assertEqual(api.runtime_status(**self.scope).state, "sleeping")
            self.assertFalse(api.list_schedule_runs(2, **self.scope))
            if self.iterations == 3:
                api.wake_runtime(**self.scope)

        await self.serve(step)
        self.assertEqual(len(times), 2)
        self.assertGreater(times[-1], times[0])
        self.assertEqual(len(api.list_schedule_notices(**self.scope)), 2)
