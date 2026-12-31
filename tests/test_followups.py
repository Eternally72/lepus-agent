"""A model may request one later check. It never starts a worker by itself."""

import json
import sqlite3
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.terminal import approval_question, tool_arguments

START = datetime(2030, 4, 21, 10, tzinfo=UTC)


def request(**kwargs):
    return api.AssistantMessage(
        tool_calls=(api.ToolCall("proposal", "schedule_followup", json.dumps(kwargs)),)
    )


class FollowUpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        workspace = self.root / "fiction"
        workspace.mkdir()
        self.scope = {"workspace": workspace, "home": self.root / "profile"}
        self.confirm = AsyncMock(return_value=True)
        self.policy = api.ToolPolicy(
            api.tool_grants("auto", workspace=workspace), self.confirm
        )
        self.instant = START
        self.model = Mock(complete=AsyncMock())

    def now(self):
        return self.instant.timestamp()

    async def ask(self, call, policy=None, **options):
        self.model.complete.side_effect = [call, api.AssistantMessage("收到")]
        self.answer = await api.run_agent(
            "过会儿帮我核对清单",
            self.model,
            now=self.now,
            policy=policy or self.policy,
            **self.scope,
            **options,
        )
        self.model.complete.side_effect = None
        return self.model.complete.await_args.args[0][-1].content

    async def test_confirmation_creates_one_future_job_and_returns_its_result_locally(
        self,
    ):
        task = "检查待办清单.md 还有哪些事项"
        result = await self.ask(request(task=task, delay_minutes=15))
        self.confirm.assert_awaited_once()
        (call,) = self.confirm.await_args.args
        self.assertIn("跟进", approval_question(call))
        preview = tool_arguments(call)
        for detail in (task, "15 分钟", "只读", "模型", "/schedule watch"):
            self.assertIn(detail, preview)
        self.assertIn("/schedule cancel 1", result)
        self.assertIn("/inbox", result)
        (plan,) = api.list_schedules(**self.scope)
        self.assertEqual(plan.next_at, START + timedelta(minutes=15))
        self.assertIsNone(plan.interval_seconds)
        self.assertTrue(plan.followup)
        self.assertEqual(
            await api.run_due_schedules(self.model, now=self.now, **self.scope), []
        )
        self.assertEqual(self.model.complete.await_count, 2)
        self.instant = plan.next_at
        self.model.complete.return_value = api.AssistantMessage("只剩更换海报。")
        (run,) = await api.run_due_schedules(
            self.model, now=self.now, policy=self.policy, **self.scope
        )
        self.assertEqual(self.model.complete.await_args.args[0][-1].content, task)
        self.assertNotIn(
            "schedule_followup",
            {t.name for t in self.model.complete.await_args.kwargs["tools"]},
        )
        (notice,) = api.list_schedule_notices(**self.scope)
        self.assertEqual(notice.run, run)
        self.assertEqual(
            api.read_schedule_notice(notice.number, **self.scope).answer,
            "只剩更换海报。",
        )
        self.assertEqual(
            await api.run_due_schedules(self.model, now=self.now, **self.scope), []
        )
        self.assertEqual(self.model.complete.await_count, 3)

    async def test_plain_reminder_keeps_exact_preview_and_no_future_provider_access(
        self,
    ):
        text = "记得给阳台浇水"
        result = await self.ask(request(mode="reminder", task=text, delay_minutes=5))
        (call,) = self.confirm.await_args.args
        self.assertIn(text, tool_arguments(call))
        self.assertIn("本地提醒", tool_arguments(call))
        self.assertIn("不调用模型", tool_arguments(call))
        self.assertNotIn("读文件", tool_arguments(call))
        self.assertIn("提醒 #1", self.answer)
        self.assertIn("/runtime start", self.answer)
        self.assertIn("/inbox", result)
        [plan] = api.list_schedules(**self.scope)
        self.assertEqual(plan.kind, "reminder")
        self.assertTrue(plan.followup)
        self.instant = plan.next_at
        with api.open_state(self.scope["home"]) as db:
            self.assertEqual(
                db.execute("SELECT followup_access FROM schedules").fetchone()[0], "{}"
            )
        (run,) = await api.run_due_schedules(now=self.now, **self.scope)
        self.assertEqual((run.status, run.task_number), ("reminded", None))
        self.assertEqual(api.schedule_result(plan.number, **self.scope), text)
        self.assertEqual(self.model.complete.await_count, 2)
        self.assertFalse(
            await api.run_due_schedules(self.model, now=self.now, **self.scope)
        )

    async def test_recurring_reminder_is_previewed_and_never_replays_the_model(self):
        rule = {
            "days": "weekdays",
            "clock": "08:30",
            "zone": "Asia/Shanghai",
            "max_runs": 2,
        }
        text = "早会上报进度"
        result = await self.ask(request(task=text, mode="reminder", repeat=rule))
        self.confirm.assert_awaited_once()
        preview = tool_arguments(self.confirm.await_args.args[0])
        for detail in (
            text,
            "周一至周五",
            "08:30",
            "Asia/Shanghai",
            "共 2 次",
            "不调用模型",
        ):
            self.assertIn(detail, preview)
        self.assertNotIn("仅一次", preview)
        self.assertIn("共 2 次", self.answer)
        self.assertIn("/schedule cancel 1", result)
        (plan,) = api.list_schedules(**self.scope)
        self.assertEqual(plan.next_at, datetime(2030, 4, 22, 0, 30, tzinfo=UTC))
        self.assertEqual(
            (plan.kind, plan.remaining, plan.followup), ("reminder", 2, True)
        )
        for offset in (0, 1, 2):
            self.instant = plan.next_at + timedelta(days=offset)
            runs = await api.run_due_schedules(self.model, now=self.now, **self.scope)
            self.assertEqual(
                [r.status for r in runs], ["reminded"] if offset < 2 else []
            )
        (plan,) = api.list_schedules(**self.scope)
        self.assertEqual((plan.status, plan.remaining), ("finished", 0))
        self.assertEqual(api.schedule_result(plan.number, **self.scope), text)
        self.assertEqual(self.model.complete.await_count, 2)

    async def test_daily_reminder_includes_no_end_date_and_can_be_refused(self):
        self.confirm.return_value = False
        await self.ask(
            request(
                task="浇水", mode="reminder", repeat={"days": "daily", "clock": "18:00"}
            )
        )
        self.confirm.assert_awaited_once()
        preview = tool_arguments(self.confirm.await_args.args[0])
        for detail in ("每天", "本机时区", "持续至取消"):
            self.assertIn(detail, preview)
        self.assertFalse(api.list_schedules(**self.scope))

    async def test_without_confirmation_or_after_refusal_no_job_is_saved(self):
        call = request(task="检查截图清单", delay_minutes=1)
        grants = {"schedule_followup": api.Permission.ALLOW}
        blocked = await self.ask(call, api.ToolPolicy(grants))
        self.assertIn("拒绝", blocked)
        self.assertNotIn("schedule_followup", self.offered())
        self.confirm.return_value = False
        declined = await self.ask(call, api.ToolPolicy(grants, self.confirm))
        self.confirm.assert_awaited_once()
        self.assertIn("拒绝", declined)
        self.assertIn("未登记跟进", self.answer)
        self.assertEqual(api.list_schedules(**self.scope), [])

    def offered(self):
        return {t.name for t in self.model.complete.await_args.kwargs["tools"]}

    async def test_unsupported_or_sensitive_tasks_do_not_reach_review(self):
        for args in (
            {},
            {"delay_minutes": True},
            {"delay_minutes": 1, "mode": "repeat"},
            {"mode": "check", "repeat": {"days": "daily", "clock": "09:00"}},
            {
                "mode": "reminder",
                "delay_minutes": 5,
                "repeat": {"days": "daily", "clock": "09:00"},
            },
            {
                "mode": "reminder",
                "repeat": {"days": "daily", "clock": "09:00", "max_runs": 0},
            },
            {
                "mode": "reminder",
                "repeat": {"days": "daily", "clock": "09:00", "max_runs": True},
            },
            {
                "mode": "reminder",
                "repeat": {"days": "daily", "clock": "09:00", "use_model": True},
            },
            {"mode": "reminder", "repeat": {"clock": "09:00"}},
            {"mode": "reminder", "repeat": {"days": "daily", "clock": "09:75"}},
            {"mode": "reminder", "repeat": {"days": "weekly", "clock": "08:30"}},
            {
                "mode": "reminder",
                "repeat": {"days": "daily", "clock": "09:00", "zone": "No/Such"},
            },
            {"mode": "reminder", "repeat": "every hour"},
            {"delay_minutes": 1, "mode": True},
            {"delay_minutes": 0},
            {"at": "2030-04-21T10:01:00"},
            {"at": "2030-04-21T18:00:00+08:00"},
            {"at": "2031-04-21T10:00:01Z"},
            {"at": "2030-04-21T10:01:00Z", "delay_minutes": 1},
            {"at": "2030-04-21T10:01:00Z", "interval": 1},
            {"delay_minutes": 10, "task": "检查密码：fiction"},
            {"delay_minutes": 10, "task": "白名单\u202e伪造"},
            {"delay_minutes": 10, "task": "查" * 1201},
        ):
            with self.subTest(args=args):
                await self.ask(request(**({"task": "检查"} | args)))
                self.confirm.assert_not_awaited()
                self.assertEqual(api.list_schedules(**self.scope), [])

    async def test_relative_deadline_starts_after_consent_and_expired_time_is_rejected(
        self,
    ):
        async def confirm(_):
            self.instant += timedelta(minutes=2)
            return True

        self.confirm.side_effect = confirm
        receipt = await self.ask(request(task="检查一", at="2030-04-21T18:01+08:00"))
        self.assertIn("未来", receipt)
        self.assertEqual(api.list_schedules(**self.scope), [])
        await self.ask(request(task="检查二", delay_minutes=12))
        await self.ask(request(task="检查三", at="2030-04-21T18:30+08:00"))
        third, second = api.list_schedules(**self.scope)
        self.assertEqual(second.next_at, START + timedelta(minutes=16))
        self.assertEqual(third.next_at, START + timedelta(minutes=30))

    async def test_dispatch_requires_both_grants_and_cannot_learn_or_recursively_schedule(
        self,
    ):
        grants = {
            **self.policy.overrides,
            "read_file": api.Permission.DENY,
            "skill_view": api.Permission.DENY,
            "echo": api.Permission.DENY,
        }
        await self.ask(
            request(task="核对最新清单", delay_minutes=1),
            api.ToolPolicy(grants, self.confirm),
            memory_policy=api.MemoryPolicy(read="off"),
            skill_policy=api.SkillPolicy(activation="off"),
        )
        (self.scope["home"] / "memories").mkdir(exist_ok=True)
        (self.scope["home"] / "memories/USER.md").write_text("不应发送的内容")
        self.instant += timedelta(minutes=1)
        wider = api.ToolPolicy(
            {
                **api.tool_grants("auto", workspace=self.scope["workspace"]),
                "web_fetch": api.Permission.ALLOW,
                "memory_write": api.Permission.ALLOW,
                "current_time": api.Permission.DENY,
                "memory": api.Permission.ALLOW,
            },
            self.confirm,
        )
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall("w", "memory", "{}"),
                    api.ToolCall("r", "read_file", "{}"),
                    api.ToolCall("x", "schedule_followup", "{}"),
                )
            ),
            api.AssistantMessage("检查结束"),
        ]
        (run,) = await api.run_due_schedules(
            self.model,
            policy=wider,
            now=self.now,
            memory_policy=api.MemoryPolicy(write="auto"),
            skill_policy=api.SkillPolicy(activation="auto", learning="auto"),
            **self.scope,
        )
        self.assertEqual(run.status, "completed")
        self.assertEqual(self.offered(), {"list_files", "search_files"})
        sent = self.model.complete.await_args.args[0]
        self.assertNotIn("不应发送", str(sent))
        self.assertTrue(all("拒绝" in m.content for m in sent[-3:]))
        self.assertEqual(len(api.list_schedules(**self.scope)), 1)
        self.confirm.assert_awaited_once()

    async def test_downgrade_to_manual_hides_memory_even_for_a_previously_approved_check(
        self,
    ):
        await self.ask(request(task="查询晨星计划", delay_minutes=1))
        self.assertIn("memory_search", self.offered())
        self.instant += timedelta(minutes=1)
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall("attempt", "memory_search", '{"query":"晨星"}'),
                )
            ),
            api.AssistantMessage("无法读取。"),
        ]
        await api.run_due_schedules(
            self.model,
            policy=self.policy,
            now=self.now,
            memory_policy=api.MemoryPolicy(read="manual"),
            **self.scope,
        )
        self.assertNotIn("memory_search", self.offered())
        self.assertIn("拒绝", self.model.complete.await_args.args[0][-1].content)
        self.confirm.assert_awaited_once()

    async def test_corrupt_grant_fails_one_occurrence_and_does_not_block_another(self):
        await self.ask(request(task="检查定时跟进", delay_minutes=1))
        self.instant += timedelta(minutes=1)
        api.create_schedule("普通检查", at=self.instant, **self.scope)
        with sqlite3.connect(self.scope["home"] / "state.db") as db:
            db.execute("UPDATE schedules SET followup_access='{}' WHERE number=1")
        db.close()
        self.model.complete.return_value = api.AssistantMessage("正常")
        runs = await api.run_due_schedules(self.model, now=self.now, **self.scope)
        self.assertEqual([r.status for r in runs], ["failed", "completed"])
        self.assertEqual(self.model.complete.await_count, 3)
        self.assertEqual(self.model.complete.await_args.args[0][-1].content, "普通检查")

    async def test_replay_after_cancellation_never_rearms_the_same_request(self):
        def pause(event):
            if event.kind == "tool.succeeded":
                api.request_pause(1, **self.scope)

        original = request(task="核对进展", delay_minutes=10)
        self.model.complete.side_effect = [original]
        with self.assertRaises(api.TaskPaused):
            await api.run_agent(
                "安排跟进",
                self.model,
                now=self.now,
                resumable=True,
                policy=self.policy,
                on_event=pause,
                **self.scope,
            )
        api.cancel_schedule(1, **self.scope)
        self.instant += timedelta(minutes=1)
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "second", "schedule_followup", original.tool_calls[0].arguments
                    ),
                )
            ),
            api.AssistantMessage("未重复"),
        ]
        answer = await api.resume_task(
            1, self.model, now=self.now, policy=self.policy, **self.scope
        )
        (plan,) = api.list_schedules(**self.scope)
        self.assertEqual(plan.status, "cancelled")
        self.confirm.assert_awaited_once()
        self.assertIn(
            "/schedule show 1", self.model.complete.await_args.args[0][-1].content
        )
        self.assertIn("已取消", answer)
        self.assertNotIn("/schedule watch", answer)

    async def test_one_turn_cannot_duplicate_a_job_even_without_resume_journaling(self):
        original = request(task="检查稿件", delay_minutes=1)
        self.model.complete.side_effect = [
            original,
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "another", "schedule_followup", original.tool_calls[0].arguments
                    ),
                )
            ),
            api.AssistantMessage("已处理"),
        ]
        answer = await api.run_agent(
            "稍后看一下稿件", self.model, now=self.now, policy=self.policy, **self.scope
        )
        self.assertEqual(len(api.list_schedules(**self.scope)), 1)
        self.assertIn("未重复", self.model.complete.await_args.args[0][-1].content)
        self.assertEqual(answer.count("/schedule show 1"), 1)
        self.confirm.assert_awaited_once()

    async def test_refused_request_does_not_prompt_again_in_another_timezone(self):
        self.confirm.return_value = False
        self.model.complete.side_effect = [
            request(task="检查清单", at="2030-04-21T10:30Z"),
            request(task="检查清单", at="2030-04-21T18:30+08:00"),
            api.AssistantMessage("不再询问"),
        ]
        await api.run_agent(
            "稍后核对", self.model, now=self.now, policy=self.policy, **self.scope
        )
        self.confirm.assert_awaited_once()
        self.assertFalse(api.list_schedules(**self.scope))

    async def test_followup_loads_approved_skill_and_reads_the_file_as_of_dispatch(
        self,
    ):
        skill = Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md"
        with api.open_registry(**self.scope) as registry:
            path = registry.project_dir / "project-guide" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(skill.read_bytes())
            item = registry.register("project/project-guide")
            registry.set_enabled(item.ref, True, version=item.version)
        (self.scope["home"] / "memories").mkdir(exist_ok=True)
        (self.scope["home"] / "memories/USER.md").write_text("使用中文标题")
        guide = self.scope["workspace"] / "README.md"
        guide.write_text("初稿")
        await self.ask(request(task="$project-guide 阅读 README.md", delay_minutes=10))
        guide.write_text("启动新版")
        self.instant += timedelta(minutes=10)
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(api.ToolCall("file", "read_file", '{"path":"README.md"}'),)
            ),
            api.AssistantMessage("启动新版"),
        ]
        (run,) = await api.run_due_schedules(
            self.model,
            **self.scope,
            now=self.now,
            policy=self.policy,
            skill_policy=api.SkillPolicy(activation="auto", learning="auto"),
            memory_policy=api.MemoryPolicy(write="auto"),
        )
        self.assertEqual(run.status, "completed")
        sent = self.model.complete.await_args.args[0]
        self.assertIn("使用中文标题", sent[0].content)
        self.assertIn("每条启动命令附带文件名和行号", sent[0].content)
        self.assertEqual(sent[-1].content, "README.md:1: 启动新版")
        self.assertEqual((await api.session_memory(**self.scope)).unprocessed, 0)

    async def test_replaced_workspace_cannot_inherit_permissions(self):
        await self.ask(request(task="核对项目", delay_minutes=1))
        root = self.scope["workspace"]
        root.rename(self.root / "prior")
        root.mkdir()
        self.instant += timedelta(minutes=1)
        (run,) = await api.run_due_schedules(self.model, now=self.now, **self.scope)
        self.assertEqual(run.status, "failed")
        self.assertEqual(self.model.complete.await_count, 2)
