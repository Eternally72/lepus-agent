"""Local schedules exercised at the public Python API."""

import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api

START = datetime(2030, 3, 1, 8, 30, tzinfo=timezone(timedelta(hours=8)))


class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_ticks_use_existing_memory_but_cannot_reteach_the_same_request(self):
        policy = api.MemoryPolicy(write="auto")
        skills = api.SkillPolicy(learning="auto", activation="auto")
        notes = self.home / "memories"
        notes.mkdir(parents=True)
        (notes / "USER.md").write_text("偏好使用中文标题。")
        prompt = "我喜欢用表格展示数据，整理蓝湖项目进度。"
        api.create_schedule(prompt, at=START, interval_seconds=60, **self.scope)
        for i in range(3):
            (run,) = await api.run_due_schedules(
                self.provider,
                **self.scope,
                memory_policy=policy,
                skill_policy=skills,
                now=Mock(return_value=START.timestamp() + 60 * i),
            )
            self.assertEqual(run.status, "completed")
            call = self.provider.complete.await_args
            self.assertIn("偏好使用中文标题", call.args[0][0].content)
            names = {tool.name for tool in call.kwargs["tools"]}
            self.assertIn("memory_search", names)
            self.assertFalse(names & {"memory", "memory_write", "learn_procedure"})
        self.assertEqual(len(api.list_tasks(**self.scope)), 3)
        self.assertEqual(self.provider.complete.await_count, 3)
        self.assertEqual((await api.session_memory(**self.scope)).unprocessed, 0)
        await api.run_agent(
            prompt,
            self.provider,
            memory_policy=policy,
            skill_policy=skills,
            **self.scope,
        )
        self.assertEqual((await api.session_memory(**self.scope)).unprocessed, 1)

    async def test_slow_predecessor_does_not_make_later_job_replay_backlog(self):
        api.create_schedule("slow", at=START, **self.scope)
        api.create_schedule("periodic", at=START, interval_seconds=60, **self.scope)
        now = START.timestamp()

        async def consume(*args, **kwargs):
            nonlocal now
            now = START.timestamp() + 181
            return api.AssistantMessage("ok")

        self.provider.complete.side_effect = consume
        _, periodic = await api.run_due_schedules(
            self.provider, **self.scope, now=lambda: now
        )
        self.assertEqual(periodic.due_at, START + timedelta(seconds=180))
        self.assertEqual(
            api.list_schedules(**self.scope)[0].next_at, START + timedelta(seconds=240)
        )
        self.assertEqual(
            await api.run_due_schedules(
                self.provider, **self.scope, now=lambda: now + 5
            ),
            [],
        )

    async def test_relative_paths_stay_bound_to_initial_project_even_when_host_changes_cwd(
        self,
    ):
        import os
        from contextlib import chdir

        other = self.work / "subdir"
        other.mkdir()
        for prompt in ("first", "second"):
            api.create_schedule(prompt, at=START, **self.scope)

        async def move(*args, **kwargs):
            os.chdir(other)
            return api.AssistantMessage("ok")

        self.provider.complete.side_effect = move
        with chdir(self.work):
            runs = await api.run_due_schedules(
                self.provider,
                workspace=Path("."),
                home=Path("../profile"),
                now=START.timestamp,
            )
        self.assertEqual([r.task_number for r in runs], [1, 2])
        self.assertEqual(len(api.list_tasks(**self.scope)), 2)
        self.assertEqual(api.list_tasks(home=self.home, workspace=self.work.parent), [])

    async def test_bad_clock_cannot_consume_a_trigger_or_schedule_everything(self):
        api.create_schedule("保留计划", at=START, **self.scope)
        for invalid in (float("inf"), float("nan"), "tomorrow", True, 10**100):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                await api.run_due_schedules(
                    self.provider, now=Mock(return_value=invalid), **self.scope
                )
        self.provider.complete.assert_not_awaited()
        self.assertEqual(api.list_schedule_runs(1, **self.scope), [])
        self.assertEqual(api.list_schedules(**self.scope)[0].status, "active")

    def test_worker_crash_is_not_retried_and_completed_answer_wins_over_missing_ack(
        self,
    ):
        import asyncio
        import subprocess
        import sys

        for number, stop, expected in [
            (1, "model.started", "interrupted"),
            (2, "turn.completed", "completed"),
        ]:
            api.create_schedule(
                "定时检查", at=START, interval_seconds=600, **self.scope
            )
            killed = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    """
import os, asyncio, sys
from pathlib import Path
from lepus_agent import api
class Model:
    async def complete(self,*args,**kwargs):
        return api.AssistantMessage("committed")
asyncio.run(api.serve_runtime(Model(),home=Path(sys.argv[1]),workspace=Path(sys.argv[2]),
    now=lambda:float(sys.argv[3]),on_event=lambda e: os._exit(47) if e.kind==sys.argv[4] else None))
""",
                    str(self.home),
                    str(self.work),
                    str(START.timestamp()),
                    stop,
                ],
                capture_output=True,
                check=False,
                text=True,
                timeout=12,
            )
            self.assertEqual(killed.returncode, 47, killed.stderr)
            self.assertEqual(api.runtime_status(**self.scope).state, "interrupted")
            (run,) = api.list_schedule_runs(number, **self.scope)
            self.assertEqual(run.status, expected)
            (notice,) = api.list_schedule_notices(**self.scope)
            self.assertEqual(notice.run, run)
            self.assertEqual(
                api.read_schedule_notice(
                    notice.number, **self.scope, mark_read=True
                ).answer,
                "committed" if expected == "completed" else None,
            )
            self.assertEqual(
                asyncio.run(
                    api.run_due_schedules(
                        self.provider, **self.scope, now=START.timestamp
                    )
                ),
                [],
            )
            self.assertEqual(api.list_schedule_runs(number, **self.scope), [run])
            self.assertEqual(api.list_schedule_notices(**self.scope), [])
            self.assertEqual(
                len(api.list_schedule_notices(**self.scope, unread_only=False)), number
            )
            self.assertEqual(
                api.list_schedules(**self.scope)[0].status,
                "paused" if number == 1 else "active",
            )
        self.assertEqual(api.schedule_result(2, **self.scope), "committed")
        self.provider.complete.assert_not_awaited()

    async def test_parallel_dispatcher_cannot_overlap_and_pending_cancellation_is_rechecked(
        self,
    ):
        import asyncio

        started, release = asyncio.Event(), asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await release.wait()
            return api.AssistantMessage("ok")

        self.provider.complete.side_effect = block
        api.create_schedule("先执行", at=START, interval_seconds=60, **self.scope)
        api.create_schedule("稍后取消", at=START, **self.scope)
        first = asyncio.create_task(
            api.run_due_schedules(self.provider, **self.scope, now=START.timestamp)
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            (current,) = api.list_schedule_runs(1, **self.scope)
            self.assertEqual(current.status, "running")
            self.assertIsNotNone(current.task_number)
            other = Mock(
                complete=AsyncMock(return_value=api.AssistantMessage("overlap"))
            )
            self.assertEqual(
                await api.run_due_schedules(
                    other, **self.scope, now=lambda: START.timestamp() + 180
                ),
                [],
            )
            other.complete.assert_not_awaited()
            api.cancel_schedule(2, **self.scope)
            api.pause_schedule(1, **self.scope)
        finally:
            release.set()
            await first
        self.assertEqual(len(first.result()), 1)
        self.assertEqual(api.list_schedules(**self.scope)[1].status, "paused")
        self.assertEqual(api.list_schedule_runs(2, **self.scope), [])

    async def test_exiting_dispatcher_interrupts_only_current_claim_and_preserves_pending_plans(
        self,
    ):
        import asyncio

        api.create_schedule("正在执行", at=START, interval_seconds=60, **self.scope)
        api.create_schedule("下一个", at=START, **self.scope)
        self.provider.complete.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await api.run_due_schedules(
                self.provider, **self.scope, now=START.timestamp
            )
        self.assertEqual(api.list_schedule_runs(1, **self.scope)[0].status, "cancelled")
        self.assertEqual(api.list_schedules(**self.scope)[1].status, "paused")
        self.assertEqual(api.list_schedule_runs(2, **self.scope), [])
        self.provider.complete.side_effect = None
        (next_run,) = await api.run_due_schedules(
            self.provider, **self.scope, now=START.timestamp
        )
        self.assertEqual(next_run.schedule_number, 2)

    async def test_provider_failure_is_isolated_and_latest_error_never_returns_an_old_answer(
        self,
    ):
        api.create_schedule("第一项", at=START, interval_seconds=60, **self.scope)
        one = await api.run_due_schedules(
            self.provider, **self.scope, now=START.timestamp
        )
        now = START.timestamp() + 60
        api.create_schedule("第二项", at=START + timedelta(minutes=1), **self.scope)
        self.provider.complete.side_effect = [
            api.ProviderError("secret text"),
            api.AssistantMessage("第二项完成"),
        ]
        runs = await api.run_due_schedules(self.provider, **self.scope, now=lambda: now)
        self.assertEqual([r.status for r in runs], ["failed", "completed"])
        self.assertNotIn("secret", repr(runs))
        with self.assertRaises(ValueError):
            api.schedule_result(1, **self.scope)
        self.assertEqual(
            api.schedule_result(1, task_number=one[0].task_number, **self.scope), "ok"
        )
        with self.assertRaises(ValueError):
            api.schedule_result(2, task_number=one[0].task_number, **self.scope)
        self.assertEqual(api.schedule_result(2, **self.scope), "第二项完成")
        self.assertEqual(api.list_schedules(**self.scope)[1].status, "paused")

    async def test_exhausted_budget_records_task_and_pauses_future_ticks_before_dispatch(
        self,
    ):
        api.create_schedule("低额度", at=START, interval_seconds=60, **self.scope)
        (run,) = await api.run_due_schedules(
            self.provider,
            **self.scope,
            now=START.timestamp,
            limits=api.TokenLimits(project=0),
            record_runs=True,
        )
        self.assertEqual(run.status, "blocked")
        self.assertEqual(
            api.read_task(number=run.task_number, **self.scope).status, "failed"
        )
        self.assertEqual(api.list_schedules(**self.scope)[0].status, "paused")
        self.assertEqual(len(api.list_runs(**self.scope)), 1)
        with self.assertRaises(ValueError):
            api.schedule_result(1, **self.scope)
        self.assertEqual(
            await api.run_due_schedules(
                self.provider, **self.scope, now=lambda: START.timestamp() + 120
            ),
            [],
        )
        self.provider.complete.assert_not_awaited()

    async def test_no_interactive_approvals_or_escalation_for_scheduled_calls(self):
        confirm = AsyncMock(return_value=True)
        review = AsyncMock(return_value=True)
        policy = api.ToolPolicy(
            api.tool_grants("web,sandbox", {"read_file": api.Permission.DENY}),
            confirm,
            review,
        )
        api.create_schedule("无人值守", at=START, **self.scope)
        self.provider.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "1",
                        "memory",
                        '{"action":"add","target":"user","content":"demo"}',
                    ),
                    api.ToolCall(
                        "2", "web_fetch", '{"url":"https://offline.invalid/"}'
                    ),
                    api.ToolCall("3", "read_file", '{"path":"a"}'),
                )
            ),
            api.AssistantMessage("已保存。"),
        ]
        (run,) = await api.run_due_schedules(
            self.provider, **self.scope, now=START.timestamp, policy=policy
        )
        self.assertEqual(run.status, "completed")
        self.assertIn("拒绝", api.schedule_result(1, **self.scope))
        offered = {t.name for t in self.provider.complete.await_args.kwargs["tools"]}
        self.assertFalse(offered & {"web_fetch", "sandbox_run", "read_file", "memory"})
        task = api.read_task(number=run.task_number, **self.scope)
        self.assertEqual(task.verification, "denied")
        self.assertEqual(
            len([p for p in task.checkpoints if p.kind == "tool.denied"]), 3
        )
        self.assertEqual(task.receipts, ())
        confirm.assert_not_awaited()
        review.assert_not_awaited()
        self.assertFalse((self.home / "memories/USER.md").exists())

    async def test_restart_coalesces_overdue_interval_preserving_phase_and_results(
        self,
    ):
        plan = api.create_schedule(
            "定期复盘", at=START, interval_seconds=600, **self.scope
        )
        now = START.timestamp() + 1950
        self.provider.complete.side_effect = [
            api.AssistantMessage("first"),
            api.AssistantMessage("last"),
        ]

        async def tick():
            return await api.run_due_schedules(
                self.provider, **self.scope, now=lambda: now
            )

        (first,) = await tick()
        self.assertEqual(first.due_at, START + timedelta(minutes=30))
        self.assertEqual(await tick(), [])
        self.assertEqual(
            api.list_schedules(**self.scope)[0].next_at, START + timedelta(minutes=40)
        )
        api.pause_schedule(plan.number, **self.scope)
        now += 3600
        self.assertEqual(await tick(), [])
        api.resume_schedule(plan.number, **self.scope)
        (second,) = await tick()
        self.assertEqual(second.due_at, START + timedelta(minutes=90))
        self.assertEqual(
            api.schedule_result(1, task_number=first.task_number, **self.scope), "first"
        )
        self.assertEqual(api.schedule_result(1, **self.scope), "last")
        self.assertEqual(api.list_schedule_runs(1, **self.scope), [second, first])
        self.assertNotIn("first", str(self.provider.complete.await_args.args[0]))
        api.cancel_schedule(plan.number, **self.scope)
        now += 100000
        self.assertEqual(await tick(), [])
        self.assertEqual(self.provider.complete.await_count, 2)

    async def test_tick_runs_only_due_plan_once_and_links_a_normal_task_and_result(
        self,
    ):
        now = START.timestamp()
        plan = api.create_schedule("演示问题", at=START, **self.scope)
        self.assertEqual(
            await api.run_due_schedules(
                self.provider, **self.scope, now=lambda: now - 1
            ),
            [],
        )
        self.provider.complete.assert_not_awaited()
        runs = await api.run_due_schedules(self.provider, **self.scope, now=lambda: now)
        self.assertEqual(
            await api.run_due_schedules(
                self.provider, **self.scope, now=lambda: now + 60
            ),
            [],
        )
        (run,) = runs
        self.assertEqual(
            (run.schedule_number, run.due_at, run.status), (1, START, "completed")
        )
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(task.number, run.task_number)
        self.assertEqual(api.list_schedule_runs(plan.number, **self.scope), runs)
        self.assertEqual(api.schedule_result(plan.number, **self.scope), "ok")
        self.assertEqual(api.list_schedules(**self.scope)[0].status, "finished")
        self.assertEqual(
            self.provider.complete.await_args.args[0][-1].content, "演示问题"
        )
        self.provider.complete.assert_awaited_once()
        self.assertNotIn("演示问题", repr(runs))

    def test_pause_resume_cancel_affect_only_the_requested_workspace(self):
        number = api.create_schedule(
            "间隔", at=START, interval_seconds=600, **self.scope
        ).number
        other = dict(self.scope, workspace=self.work.parent)
        with self.assertRaises(ValueError):
            api.cancel_schedule(number, **other)
        self.assertEqual(api.pause_schedule(number, **self.scope).status, "paused")
        self.assertEqual(api.resume_schedule(number, **self.scope).next_at, START)
        self.assertEqual(api.cancel_schedule(number, **self.scope).status, "cancelled")
        (plan,) = api.list_schedules(**self.scope)
        self.assertIsNone(plan.next_at)
        for operation in (api.pause_schedule, api.resume_schedule, api.cancel_schedule):
            with self.assertRaises(ValueError):
                operation(number, **self.scope)
            with self.assertRaises(ValueError):
                operation(True, **self.scope)

    def test_invalid_schedule_is_rejected_before_opening_a_profile(self):
        for prompt, at, interval in [
            ("", START, None),
            ("   ", START, None),
            ("q", START.replace(tzinfo=None), None),
            ("q", START, True),
            ("q", START, 0),
            ("q", START, 59),
            ("q", START, 60.5),
            ("q", START, 10**30),
            ("q" * 65537, START, None),
        ]:
            with self.subTest(at=at, interval=interval), self.assertRaises(ValueError):
                api.create_schedule(
                    prompt, at=at, interval_seconds=interval, **self.scope
                )
        self.assertFalse(self.home.exists())

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.work = root / "project"
        self.work.mkdir()
        self.home = root / "profile"
        self.scope = {"home": self.home, "workspace": self.work}
        self.provider = Mock(
            complete=AsyncMock(return_value=api.AssistantMessage("ok"))
        )

    def test_local_plan_is_scoped_and_does_not_start_a_task(self):
        self.assertEqual(api.list_schedules(**self.scope), [])
        self.assertFalse(self.home.exists())
        plan = api.create_schedule("私密问题", at=START, **self.scope)
        self.assertEqual(plan.next_at, datetime(2030, 3, 1, 0, 30, tzinfo=UTC))
        self.assertEqual(
            (plan.number, plan.status, plan.interval_seconds), (1, "active", None)
        )
        self.assertEqual(api.list_schedules(**self.scope), [plan])
        self.assertNotIn("私密问题", repr(plan))
        self.assertEqual(api.list_tasks(**self.scope), [])
        self.assertEqual(
            api.list_schedules(home=self.home, workspace=self.work.parent), []
        )
