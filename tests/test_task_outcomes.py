"""A saved assistant message, a tool receipt and fulfilment are different facts."""

import asyncio
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.schedules.commands import run_summary
from lepus_agent.tasks.report import task_summary
from tests.test_general_tools import Scenario
from tests.test_requested_lessons import LESSON, PROMPT, REQUEST


class Report(Scenario):
    def __init__(self, answer, *calls):
        super().__init__(*calls)
        self.answer = answer

    async def complete(self, messages, *, tools=()):
        response = await super().complete(messages, tools=tools)
        return response if response.tool_calls else api.AssistantMessage(self.answer)


class OutcomeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.scope = {"workspace": root, "home": root / ".test"}
        self.options = dict(
            **self.scope,
            memory_policy=api.MemoryPolicy(read="off", write="off"),
            policy=api.ToolPolicy(
                api.tool_grants("workspace,workflows"),
                confirm=AsyncMock(return_value=True),
            ),
            skill_policy=api.SkillPolicy(learning="auto", observation_calls=0),
        )
        (root / "清单.md").write_text("负责人是小苏，还有三项未结。")
        self.plan = ("list_files", {}), ("read_file", {"path": "清单.md"})

    async def test_read_success_cannot_certify_a_missing_file_or_teach_the_workflow(
        self,
    ):
        claim = "交接日报已经写入日报.md。"
        for session in ("one", "two"):
            answer = await api.run_agent(
                "请读取清单.md，整理未结事项，写入日报.md。",
                Report(claim, *self.plan),
                session_id=session,
                **self.options,
            )
            self.assertNotIn(claim, answer)
            self.assertIn("写入", answer)
        self.assertFalse((self.scope["workspace"] / "日报.md").exists())
        task = api.list_tasks(**self.scope)[0]
        self.assertEqual((task.status, task.verification), ("completed", "executed"))
        self.assertEqual(task.outcome, "unmet")
        self.assertIn("未达成", task_summary(task))
        self.assertFalse(api.suggest_workflows(**self.scope))

    async def test_explicit_failure_is_not_a_successful_example(self):
        refusal = "我没能完成这份日报，无法确认负责人。"
        for i in range(2):
            answer = await api.run_agent(
                "请检查清单.md，准备交接日报，列出负责人和未结事项。",
                Report(refusal, *self.plan),
                session_id=f"case{i}",
                **self.options,
            )
            self.assertEqual(answer, refusal)
        self.assertEqual(api.list_tasks(**self.scope)[0].outcome, "unmet")
        self.assertFalse(api.suggest_workflows(**self.scope))

    async def test_plain_answers_and_explanations_are_preserved(self):
        for prompt, text in (
            ("如何判断文件已写入？", "检查日志中的“已写入文件”记录。"),
            ("翻译这段话", "The file has been saved."),
            ("清单.md 以前改过吗？", "清单.md 已经更新过了。"),
            ("写一个保存文件的示例", 'print("已写入日志.txt")'),
            ("哪些测试失败了？", "部分测试失败了。"),
            ("把估计更新到 2.5 倍", "已更新为 2.5 倍。"),
            ("Update the budget from 1.5 to 2.25", "Done"),
        ):
            answer = await api.run_agent(prompt, Report(text), **self.options)
            self.assertEqual(answer, text)
            self.assertEqual(api.list_tasks(**self.scope)[0].outcome, "answered")

    async def test_no_tools_does_not_certify_a_write(self):
        for prompt, claim in (
            ("创建文件 foo.txt", "已创建 foo.txt。"),
            ("Write the report to foo.txt", "I saved the report to foo.txt."),
            ("保存到工作区的日志里", "完成"),
        ):
            answer = await api.run_agent(prompt, Report(claim), **self.options)
            self.assertNotEqual(answer, claim)
            self.assertEqual(api.list_tasks(**self.scope)[0].outcome, "unmet")

    async def test_schedule_and_notice_do_not_equate_saved_with_success(self):
        at = datetime(2030, 6, 1, tzinfo=UTC)
        api.create_schedule("查天气", at=at, **self.scope)
        (run,) = await api.run_due_schedules(
            Report("查询完成", ("web_search", {"query": "天气"})),
            now=at.timestamp,
            **self.scope,
        )
        self.assertEqual((run.status, run.outcome), ("completed", "blocked"))
        notice = api.read_schedule_notice(1, **self.scope)
        self.assertEqual(notice.run, run)
        self.assertIn("操作未完成", run_summary(notice.run))
        self.assertNotIn("查询完成", notice.answer)

    async def test_learning_does_not_keep_the_completed_conversation_locked(self):
        entered, release = asyncio.Event(), asyncio.Event()
        delivered = []

        async def review(*args, **kwargs):
            entered.set()
            await release.wait()
            return LESSON

        actor = asyncio.create_task(
            api.run_agent(
                PROMPT + REQUEST,
                Scenario(),
                session_id="conversation",
                on_answer=delivered.append,
                observation_provider=Mock(complete=AsyncMock(side_effect=review)),
                skill_policy=api.SkillPolicy(learning="auto", observation_calls=1),
                memory_policy=self.options["memory_policy"],
                **self.scope,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            self.assertEqual(delivered, ["完成"])
            self.assertFalse(actor.done())
            await api.run_agent(
                "接着聊", Scenario(), session_id="conversation", **self.scope
            )
            self.assertEqual(len(api.list_tasks(**self.scope)), 2)
        finally:
            release.set()
            await actor
