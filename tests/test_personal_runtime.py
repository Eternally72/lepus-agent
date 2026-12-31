"""Exercise real locks, durable plans and the public interface on a virtual clock."""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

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
