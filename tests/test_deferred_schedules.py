"""A deferred approval is a recoverable task, never a stored authorization."""

import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from lepus_agent.schedules.commands import run_summary
from tests.test_general_tools import Scenario


class DeferredTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"home": root / ".data", "workspace": root}
        self.at = datetime(2030, 1, 1, tzinfo=UTC)
        self.confirm = AsyncMock(return_value=True)
        self.fetch = self.enterContext(
            patch(
                "lepus_agent.tools.web._fetch",
                new=AsyncMock(return_value="出发时间 7 点"),
            )
        )
        self.policy = api.ToolPolicy(
            api.tool_grants("workspace,web,desktop,sandbox,agents,workflows,schedule"),
            confirm=self.confirm,
        )
        self.url = "https://example.org/doc"
        self.request = ("web_fetch", {"url": self.url})
        (root / "行程.md").write_text("晚点了吗？")

    async def pending(self, *previous):
        api.create_schedule(
            "检查行程", at=self.at, interval_seconds=3600, review=True, **self.scope
        )
        model = Scenario(*previous, self.request)
        (run,) = await api.run_due_schedules(
            model, policy=self.policy, now=self.at.timestamp, **self.scope
        )
        self.assertEqual(run.status, "review")
        self.assertIn("web_fetch", model.names[0])
        self.assertFalse(
            {
                "open_app",
                "sandbox_run",
                "delegate_task",
                "schedule_followup",
                "memory",
                "skill_install",
            }
            & set(model.names[0])
        )
        self.assertNotIn(self.url, run_summary(run))
        self.assertIn("/task resume", run_summary(run))
        self.confirm.assert_not_awaited()
        self.fetch.assert_not_awaited()
        self.assertTrue(api.read_task(number=run.task_number, **self.scope).resumable)
        self.assertEqual(api.list_schedules(**self.scope)[0].status, "paused")
        self.assertFalse(
            await api.run_due_schedules(
                Scenario(),
                policy=self.policy,
                now=lambda: self.at.timestamp() + 7200,
                **self.scope,
            )
        )
        return run.task_number

    async def test_notification_does_not_request_already_resolved_approval(self):
        api.set_notifications(True, **self.scope)
        number = await self.pending()
        await api.resume_task(number, Scenario(), policy=self.policy, **self.scope)
        api.create_schedule("第二个审批", at=self.at, review=True, **self.scope)
        (review,) = await api.run_due_schedules(
            Scenario(self.request),
            policy=self.policy,
            now=self.at.timestamp,
            **self.scope,
        )
        self.assertEqual(review.status, "review")
        self.assertEqual(
            [
                n.number
                for n in api.list_schedule_notices(review_only=True, **self.scope)
            ],
            [2],
        )
        sink = AsyncMock(return_value=True)

        async def stop(_):
            api.stop_runtime(**self.scope)

        await api.serve_runtime(
            notify=sink, now=self.at.timestamp, wait=stop, **self.scope
        )
        sink.assert_awaited_once_with(api.DesktopNotice(count=2, reviews=1))

    async def test_idle_runtime_expires_stale_review_before_desktop_delivery(self):
        api.set_notifications(True, **self.scope)
        await self.pending()
        with api.open_state(self.scope["home"]) as db:
            db.execute("UPDATE task_snapshots SET expires=0")
            db.commit()
        sink = AsyncMock(return_value=True)

        async def stop(_):
            api.stop_runtime(**self.scope)

        await api.serve_runtime(
            notify=sink, now=self.at.timestamp, wait=stop, **self.scope
        )
        sink.assert_awaited_once_with(api.DesktopNotice(count=1, reviews=0))
        self.assertFalse(api.list_schedule_notices(review_only=True, **self.scope))
        with api.open_state(self.scope["home"]) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM task_snapshots").fetchone()[0], 0
            )
        self.fetch.assert_not_awaited()

    async def test_resume_uses_the_checkpoint_and_current_confirmation_exactly_once(
        self,
    ):
        task = await self.pending(("read_file", {"path": "行程.md"}))
        notice = api.read_schedule_notice(1, mark_read=True, **self.scope)
        self.assertIsNone(notice.answer)
        model = Scenario()
        answer = await api.resume_task(task, model, policy=self.policy, **self.scope)
        self.assertEqual(answer, "完成")
        self.assertEqual(model.results, ["出发时间 7 点"])
        self.assertEqual(len(model.names), 1)
        self.confirm.assert_awaited_once()
        self.assertIn(self.url, self.confirm.await_args.args[0].arguments)
        self.fetch.assert_awaited_once_with(url=self.url)
        with self.assertRaises(ValueError):
            await api.resume_task(task, model, policy=self.policy, **self.scope)
        finished = api.read_schedule_notice(1, **self.scope)
        self.assertEqual(finished.run.status, "completed")
        self.assertEqual(finished.answer, answer)
        self.assertEqual(api.schedule_result(1, **self.scope), answer)
        with api.open_state(self.scope["home"]) as db:
            for table in ("skill_observed_turns", "memory_inbox", "task_snapshots"):
                self.assertEqual(
                    db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM run_events WHERE kind='tool.started' AND tool_name='read_file'"
                ).fetchone()[0],
                1,
            )

    async def test_changed_permission_cannot_upgrade_or_auto_approve(self):
        task = await self.pending()
        self.confirm.return_value = False
        policy = api.ToolPolicy(
            {"web_fetch": api.Permission.ALLOW}, confirm=self.confirm
        )
        await api.resume_task(task, Scenario(), policy=policy, **self.scope)
        self.confirm.assert_awaited_once()
        self.fetch.assert_not_awaited()
        self.assertEqual(
            api.read_schedule_notice(1, **self.scope).run.outcome, "blocked"
        )

    async def test_read_revocation_and_no_callback_are_fail_closed(self):
        task = await self.pending()
        with self.assertRaises(ValueError):
            await api.resume_task(
                task,
                Scenario(),
                policy=api.ToolPolicy({"web_fetch": api.Permission.ALLOW}),
                **self.scope,
            )
        self.assertTrue(api.read_task(number=task, **self.scope).resumable)
        await api.resume_task(
            task,
            Scenario(),
            policy=api.ToolPolicy(
                {"web_fetch": api.Permission.DENY}, confirm=self.confirm
            ),
            **self.scope,
        )
        self.confirm.assert_not_awaited()
        self.fetch.assert_not_awaited()

    async def test_discard_and_expiry_remove_review_instead_of_replaying(self):
        number = await self.pending()
        api.discard_task(number, **self.scope)
        self.assertEqual(
            api.read_schedule_notice(1, **self.scope).run.status, "discarded"
        )
        await self.pending()
        with api.open_state(self.scope["home"]) as db:
            db.execute("UPDATE task_snapshots SET expires=0")
            db.commit()
        self.assertEqual(
            api.read_schedule_notice(2, **self.scope).run.status, "expired"
        )
        self.fetch.assert_not_awaited()

    async def test_recurring_review_must_be_resolved_before_rearming(self):
        number = await self.pending()
        with self.assertRaisesRegex(ValueError, "/task"):
            api.resume_schedule(1, **self.scope)
        api.discard_task(number, **self.scope)
        self.assertEqual(api.resume_schedule(1, **self.scope).status, "active")

    async def test_crash_between_pause_and_delivery_keeps_original_scope(self):
        task = await self.pending()
        with api.open_state(self.scope["home"]) as db:
            db.execute("UPDATE schedule_runs SET status='running'")
            db.execute("UPDATE schedules SET status='active'")
            db.commit()
        self.assertFalse(
            await api.run_due_schedules(None, now=self.at.timestamp, **self.scope)
        )
        self.assertEqual(api.read_schedule_notice(1, **self.scope).run.status, "review")
        self.assertEqual(api.list_schedules(**self.scope)[0].status, "paused")
        await api.resume_task(task, Scenario(), policy=self.policy, **self.scope)
        self.fetch.assert_awaited_once()
        with api.open_state(self.scope["home"]) as db:
            self.assertIsNone(
                db.execute("SELECT review_access FROM schedule_runs").fetchone()[0]
            )

    async def test_search_backend_change_requires_a_new_task(self):
        from dataclasses import replace

        url = "https://search.example.org/first"
        policy = api.ToolPolicy(
            api.tool_grants("web", search_url=url), confirm=self.confirm, search_url=url
        )
        api.create_schedule("查行程", at=self.at, review=True, **self.scope)
        (run,) = await api.run_due_schedules(
            Scenario(("web_search", {"query": "车次"})),
            policy=policy,
            now=self.at.timestamp,
            **self.scope,
        )
        self.assertEqual(run.status, "review")
        current = replace(policy, search_url="https://search.example.org/second")
        await api.resume_task(run.task_number, Scenario(), policy=current, **self.scope)
        self.confirm.assert_not_awaited()
        self.assertEqual(
            api.read_schedule_notice(1, **self.scope).run.outcome, "blocked"
        )

    async def test_regular_completion_keeps_no_future_capability(self):
        api.create_schedule("读文件", at=self.at, review=True, **self.scope)
        (run,) = await api.run_due_schedules(
            Scenario(), policy=self.policy, now=self.at.timestamp, **self.scope
        )
        self.assertEqual(run.status, "completed")
        with api.open_state(self.scope["home"]) as db:
            self.assertIsNone(
                db.execute("SELECT review_access FROM schedule_runs").fetchone()[0]
            )

    async def test_silent_schedule_does_not_gain_this_mode(self):
        api.create_schedule("静默检查", at=self.at, **self.scope)
        model = Scenario(self.request)
        (run,) = await api.run_due_schedules(
            model, policy=self.policy, now=self.at.timestamp, **self.scope
        )
        self.assertEqual(run.outcome, "blocked")
        self.assertNotIn("web_fetch", model.names[0])
        self.assertFalse(api.read_task(number=run.task_number, **self.scope).resumable)
        self.fetch.assert_not_awaited()
